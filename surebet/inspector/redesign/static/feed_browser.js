// Historický prehliadač kanála zmien jednej stávkovky (len čítanie, bez SSE a bez pollingu).
// Jediný transport: GET /api/feed z legacy Inšpektora:
//   bk=<wire meno stávkovky>&limit=1..200[&before=<kladné celé číslo>][&src=][&sp=][&fid=]
//   [&kinds=k1,k2][&live=0|1]   – žiadne iné kľúče, žiadne mutácie.
// Odpoveď: {epoch, seq, entries:[{q,t,k,b,s,f?,e?,sp?,c?,l?,ot?,st?,m?,mn?,si?,sn?,o?,n?,rs?,x?}]}
// entries sú zoradené od najnovších (q zostupne); ďalšia strana = before = q posledného záznamu.
// Epocha sa viaže na históriu stávkovky: pri zmene epochy sa zahodia všetky predtým načítané
// strany a začne sa od najnovšej (čísla q z inej epohy neplatia).
// HOOK pre admin.js (Main): import { mountFeedBrowser } from "./feed_browser.js";
//   pageFeed(ctx, root) { mountFeedBrowser(root, {}); }  – viď transport na konci súboru.
import { h, api, fmt, isNum, bookInfo, sportInfo, ico, btn, emptyState, skeleton, render, clear } from "./core.js";
import { renderEventDiagnostic } from "./event_diag.js";
import { mountOperatorStream, RESTART_GAP } from "./operator_stream.js";

// Wire mená stávkoviek (parameter bk); názvy na zobrazenie rieši core.bookInfo.
export const FEED_BOOKS = ["FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK"];
export const FEED_PAGE_SIZE = 200; // server akceptuje limit 1..200

// [popis, tón pillky, skupina filtra] – zhoda s legendou legacy Inšpektora (static/app.js K).
export const FEED_KINDS = {
  price_up: ["Kurz ↑", "ok", "price"], price_down: ["Kurz ↓", "bad", "price"],
  price_offered: ["Kurz ponúknutý", "ok", "price"], price_withdrawn: ["Kurz stiahnutý", "bad", "price"],
  market_new: ["Nový trh", "ok", "market"], market_removed: ["Trh odstránený", "bad", "market"],
  market_suspended: ["Trh pozastavený", "warn", "market"], market_closed: ["Trh uzavretý", "bad", "market"],
  market_reopened: ["Trh obnovený", "info", "market"], market_status: ["Stav trhu", "", "market"],
  market_redefined: ["Zmena významu", "warn", "market"],
  sel_new: ["Nový výber", "ok", "market"], sel_removed: ["Výber odstránený", "bad", "market"],
  sel_status: ["Stav výberu", "warn", "market"], sel_redefined: ["Výber zmenený", "", "market"],
  event_new: ["Nový zápas", "ok", "event"], event_removed: ["Zápas odstránený", "bad", "event"],
  event_status: ["Stav zápasu", "", "event"], event_live: ["Prechod do LIVE", "bad", "event"],
  event_score: ["Skóre", "", "event"], event_start: ["Zmena začiatku", "", "event"],
  src_snapshot: ["Snímka zdroja", "info", "src"], src_resync: ["Resynchronizácia", "info", "src"],
  src_gap: ["Medzera v dávkach", "bad", "src"], src_error: ["Chyba čítania", "bad", "src"],
  src_unreachable: ["Export nedostupný", "bad", "src"], src_reachable: ["Export dostupný", "info", "src"],
  src_usable: ["Zdroj použiteľný", "info", "src"], src_unusable: ["Zdroj nepoužiteľný", "bad", "src"],
  src_forgotten: ["Prúd zabudnutý", "bad", "src"],
};
export const FEED_GROUPS = {
  all: null, price: "price", market: "market", event: "event", src: "src",
};

// Zostaví query reťazec pre GET /api/feed. Vstup: {bk, src, sp, fid, kinds[], live, before, limit}.
// Emisované kľúče výhradne: bk, limit, before, src, sp, fid, kinds, live.
export function buildFeedQuery(f = {}) {
  const p = [["bk", f.bk || FEED_BOOKS[0]]];
  const rawLimit = +f.limit;
  const limit = Number.isFinite(rawLimit) ? Math.max(1, Math.min(FEED_PAGE_SIZE, Math.trunc(rawLimit))) : FEED_PAGE_SIZE;
  p.push(["limit", String(limit)]);
  if (Number.isInteger(f.before) && f.before > 0) p.push(["before", String(f.before)]);
  if (f.src) p.push(["src", String(f.src)]);
  if (f.sp) p.push(["sp", String(f.sp)]);
  if (f.fid) p.push(["fid", String(f.fid)]);
  const kinds = (f.kinds || []).filter((k) => typeof k === "string" && k in FEED_KINDS);
  if (kinds.length) p.push(["kinds", kinds.join(",")]);
  if (f.live === true) p.push(["live", "1"]);
  else if (f.live === false) p.push(["live", "0"]);
  return "/api/feed?" + p.map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&");
}

// Slúči stranu do zoznamu: len platné q, bez duplicít podľa q, zostupne podľa q.
export function mergeEntries(existing, page) {
  const byQ = new Map();
  for (const e of [...(existing || []), ...(page || [])]) {
    if (e && isNum(e.q) && e.q > 0) byQ.set(e.q, e);
  }
  return [...byQ.values()].sort((a, b) => b.q - a.q);
}

const sameFilters = (a, b) => a && b && JSON.stringify(a) === JSON.stringify(b);

// Čistý pager bez DOM: fetchPage(queryString) -> Promise<{epoch, seq, entries}>.
// Filter/switch = loadFirst(nové filtre); staré odpovede (gen) sa zahodia.
// Epocha iná než načítaná pri staršej strane = zahodiť všetko a načítať od najnovšej.
export function createFeedPager(fetchPage, { limit = FEED_PAGE_SIZE } = {}) {
  let gen = 0;
  const st = {
    filters: null, epoch: null, seq: null, entries: [], cursor: null,
    done: false, started: false, loading: false, error: null,
  };
  const snap = () => ({ ...st, entries: st.entries.slice() });

  async function loadFirst(filters) {
    const g = ++gen;
    const f = { ...filters };
    st.filters = f; st.loading = true; st.error = null;
    try {
      const d = await fetchPage(buildFeedQuery({ ...f, limit }));
      if (g !== gen) return snap();
      st.epoch = d?.epoch ?? null;
      st.seq = isNum(d?.seq) ? d.seq : null;
      st.entries = mergeEntries([], d?.entries);
      st.cursor = st.entries.length ? st.entries[st.entries.length - 1].q : null;
      st.done = !st.entries.length || st.cursor == null;
      st.started = true;
    } catch (e) {
      if (g !== gen) return snap();
      st.entries = []; st.cursor = null; st.done = false; st.started = true; st.error = e;
    } finally {
      if (g === gen) st.loading = false;
    }
    return snap();
  }

  async function loadOlder() {
    if (st.loading || !st.started || st.done || st.cursor == null || !st.filters) return snap();
    const g = gen;
    st.loading = true; st.error = null;
    try {
      const d = await fetchPage(buildFeedQuery({ ...st.filters, before: st.cursor, limit }));
      if (g !== gen) return snap();
      if ((d?.epoch ?? null) !== (st.epoch ?? null)) {
        // Iná história: strany z cudzej epohy sú neplatné – od najnovšej, raz.
        st.entries = []; st.cursor = null; st.done = false; st.started = false; st.epoch = null;
        st.loading = false;
        return loadFirst(st.filters);
      }
      const page = mergeEntries([], d?.entries);
      if (!page.length) { st.done = true; return snap(); }
      st.entries = mergeEntries(st.entries, page);
      st.cursor = st.entries[st.entries.length - 1].q;
      if (isNum(d?.seq)) st.seq = d.seq;
    } catch (e) {
      if (g !== gen) return snap();
      st.error = e; // načítané záznamy zostávajú; retry = ďalšie loadOlder()
    } finally {
      if (g === gen) st.loading = false;
    }
    return snap();
  }

  return {
    loadFirst, loadOlder,
    invalidate() { gen++; st.loading = false; },
    get state() { return snap(); },
  };
}

// ------------------------------------------------------------------ UI

const timeOf = (ts) => isNum(ts)
  ? new Date(ts * 1000).toLocaleTimeString("sk-SK", { hour: "2-digit", minute: "2-digit", second: "2-digit" })
  : "–";
const priceOf = (v) => isNum(v) ? v.toFixed(2) : "–";

function feedRow(e) {
  const [label, tone, ] = FEED_KINDS[e.k] || [e.k || "?", "", ""];
  const tip = `#${e.q} · prijaté inšpektorom ${isNum(e.t) ? fmt.dateTime(e.t) + " " + timeOf(e.t) : "–"}`
    + (isNum(e.ot) ? `\npozorované zberačom ${timeOf(e.ot)}` : "")
    + (isNum(e.st) ? `\nčas zdroja ${timeOf(e.st)}` : "");
  let val = "";
  if ((e.k === "price_up" || e.k === "price_down") && isNum(e.o) && isNum(e.n)) {
    const d = e.n - e.o;
    val = ` ${priceOf(e.o)} → ${priceOf(e.n)} (${d > 0 ? "+" : ""}${d.toFixed(2)})`;
  } else if (isNum(e.o) || isNum(e.n)) {
    val = ` ${isNum(e.o) ? priceOf(e.o) + " → " : ""}${isNum(e.n) ? priceOf(e.n) : ""}`;
  }
  const mk = [e.mn, e.sn].filter(Boolean).join(" › ");
  const detail = e.b && e.s && e.f ? h("details", null, h("summary", null, "Diagnostika zápasu")) : null;
  if (detail) detail.addEventListener("toggle", async () => {
    if (!detail.open || detail.childElementCount > 1) return;
    const panel = h("div", { role: "status" }, "Načítavam diagnostiku…");
    detail.append(panel);
    try {
      panel.replaceChildren(await renderEventDiagnostic({ bookmaker: e.b, source: e.s, fixtureId: e.f }));
    } catch {
      panel.textContent = "Diagnostiku zápasu sa nepodarilo zobraziť.";
    }
  });
  return h("div", { class: "fb-row", title: tip },
    h("span", { class: "fb-t num" }, timeOf(e.t)),
    h("span", { class: `pill ${tone}`.trim() }, label),
    h("div", { class: "fb-main" },
      h("div", { class: "fb-ev" },
        e.gap_after ? h("span", { class: "pill bad" }, RESTART_GAP) : null,
        e.l ? h("span", { class: "pill bad" }, "LIVE") : null,
        h("span", null, e.e || e.f || ""),
        h("span", { class: "muted" },
          ` · ${sportInfo(e.sp).label}${e.c ? ` · ${e.c}` : ""}`),
        e.rs ? h("span", { class: "pill info", title: "Zmena zistená porovnaním po resynchronizácii – medzikroky nie sú známe" }, "resync") : null),
      h("div", { class: "fb-mk num" },
        mk ? h("span", null, mk) : null,
        val ? h("span", null, val) : null,
        e.x ? h("span", { class: "muted" }, ` ${e.x}`) : null,
        e.s ? h("span", { class: "muted" }, ` · zdroj ${e.s}`) : null), detail));
}

export function mountFeedBrowser(root, opts = {}) {
  const fetchPage = opts.fetchPage || ((p) => api.get(p));
  const pager = createFeedPager(fetchPage);
  let filters = { bk: FEED_BOOKS[0], src: "", sp: "", fid: "", kinds: [], live: null, group: "all" };
  let unmounted = false;
  let stopStream;
  const liveHost = h("div");
  function stopLive() {
    stopStream?.();
    stopStream = null;
  }

  const sel = (label, value, options, onChange) => {
    const s = h("select", { class: "select fb-sel", "aria-label": label },
      options.map(([v, t]) => h("option", { value: v, selected: v === value ? true : null }, t)));
    s.addEventListener("change", () => onChange(s.value));
    return h("label", { class: "fb-field" }, h("span", { class: "fb-flabel" }, label), s);
  };

  async function refresh(first = true) {
    if (unmounted) return;
    paint();
    if (first) await pager.loadFirst(filters);
    else await pager.loadOlder();
    if (!unmounted) paint();
  }

  function paint() {
    if (unmounted) return;
    const st = pager.state;
    const kids = [];
    kids.push(h("div", { class: "fb-tools" },
      sel("Stávkovka", filters.bk, FEED_BOOKS.map((b) => [b, bookInfo(b).name]),
        (v) => { stopLive(); filters = { ...filters, bk: v }; refresh(true); }),
      sel("Režim", filters.live === null ? "all" : filters.live ? "live" : "prematch",
        [["all", "Všetko"], ["live", "LIVE"], ["prematch", "Prematch"]],
        (v) => { filters = { ...filters, live: v === "all" ? null : v === "live" }; refresh(true); }),
      sel("Typ zmien", filters.group || "all",
        [["all", "Všetky typy"], ["price", "Ceny"], ["market", "Trhy"], ["event", "Zápasy"], ["src", "Zdroje"]],
        (v) => {
          const g = FEED_GROUPS[v];
          const kinds = g ? Object.keys(FEED_KINDS).filter((k) => FEED_KINDS[k][2] === g) : [];
          filters = { ...filters, kinds, group: v };
          refresh(true);
        }),
      sel("Šport", filters.sp,
        [["", "Všetky športy"], ["football", "Futbal"], ["hockey", "Hokej"], ["tennis", "Tenis"],
         ["table-tennis", "Stolný tenis"], ["basketball", "Basketbal"], ["volleyball", "Volejbal"], ["handball", "Hádzaná"]],
        (v) => { filters = { ...filters, sp: v }; refresh(true); }),
      sel("Zdroj", filters.src,
        [["", "Všetky zdroje"], ["prematch", "Prematch"], ["live", "Live"]],
        (v) => { filters = { ...filters, src: v }; refresh(true); }),
      h("label", { class: "fb-field" },
        h("span", { class: "fb-flabel" }, "ID zápasu (voliteľné)"),
        (() => {
          const inp = h("input", { class: "input fb-sel", value: filters.fid, placeholder: "fid", autocomplete: "off" });
          inp.addEventListener("change", () => { filters = { ...filters, fid: inp.value.trim() }; refresh(true); });
          return inp;
        })()),
      btn("Obnoviť", { icon: "refresh", cls: "ghost sm", disabled: st.loading, onClick: () => refresh(true) })));
    if (opts.operator && typeof EventSource === "function") {
      kids.push(h("section", { class: "card card-pad" }, h("h2", "Živé zmeny stávkovky"),
        h("p", { class: "muted" }, "Samostatný prúd od zapnutia, bez filtrov histórie."),
        btn(stopStream ? "Zastaviť živý kanál" : "Zapnúť živý kanál", { onClick: () => {
          if (stopStream) stopLive();
          else stopStream = mountOperatorStream(liveHost, {
            bookmaker: filters.bk, inspectorOrigin: location.origin, redesignOperator: true,
          });
          paint();
        } }), liveHost));
    }

    if (st.error) {
      const status = st.error?.status;
      kids.push(h("div", { class: "banner bad fb-banner", role: "alert" },
        ico("warn", { size: 18 }),
        h("div", null,
          h("b", null, "Kanál sa nepodarilo načítať"),
          h("div", { class: "fb-banner-sub" },
            status ? `HTTP ${status}` : "Sieť alebo server nedostupný",
            st.entries.length ? " · už načítané záznamy zostávajú; skúste to znova." : "")),
        btn("Skúsiť znova", { icon: "refresh", cls: "sm", onClick: () => refresh(!st.entries.length) })));
    }

    if (!st.started && !st.error) {
      kids.push(skeleton(5));
    } else if (!st.entries.length && !st.error) {
      kids.push(st.epoch == null
        ? emptyState("Kanál nie je dostupný", "Pre vybranú stávkovku zatiaľ nie je žiadna história kanála zmien.", "list")
        : emptyState("Žiadne záznamy", "Pri zvolených filtroch server nevracia žiadne zmeny. Skúste uvoľniť filter alebo iný režim.", "list"));
    } else if (st.entries.length) {
      const list = h("div", { class: "fb-list", role: "feed", "aria-label": "História zmien" },
        st.entries.map(feedRow));
      kids.push(list);
    }

    const olderDisabled = st.loading || !st.started || st.done || st.cursor == null;
    kids.push(h("div", { class: "fb-foot" },
      h("span", { class: "muted" },
        st.started
          ? `${fmt.num(st.entries.length)} záznamov${st.seq != null ? ` · seq ${fmt.num(st.seq)}` : ""}${st.done ? " · toto je najstaršia dostupná história" : ""}`
          : "Ešte nenačítané"),
      btn(st.done && st.started ? "Staršie záznamy server nemá" : "Načítať staršie",
        { icon: "down", cls: "ghost sm", disabled: olderDisabled, onClick: () => refresh(false) })));

    render(root, h("div", { class: "fb" }, kids));
  }

  render(root, h("div", { class: "fb" }, skeleton(5)));
  refresh(true);

  return {
    unmount() { unmounted = true; stopLive(); pager.invalidate(); clear(root); },
    refresh: () => refresh(true),
  };
}

// TRANSPORT (pre Main do redesign/server.py – NEDÁVAŤ do všeobecného proxy bez kontroly):
//   Pridať `/api/feed` medzi povolené upstream GET čítania, ale LEN ako prísne kanonizovaný
//   tvar (rovnaký vzor ako _archive_read): path presne "/api/feed", bez duplicít parametrov,
//   kľúče ⊆ {bk, limit, before, src, sp, fid, kinds, live}, bk ∈ šesť wire mien
//   (FortunaSK, NikeSK, Tipos, Synottip, Stake, TipsportSK), limit celé číslo 1..200,
//   before (ak je) kladné celé číslo ≤ 2^53, live ∈ {"0","1"}, kinds ⊆ známe k1,k2... maximálne
//   31 druhov, ostatné hodnoty printable ≤ 256 znakov; query kanonizovať cez urlencode(sorted(...)).
//   GET-only, bez SSE. V mock režime bez upstreamu vrátiť 404 {"error":"not_found"} (ako iné legacy cesty).
// HOOK (pre Main do admin.js): stránka „Kanál zmien":
//   import { mountFeedBrowser } from "./feed_browser.js";
//   a v mount() vetva stránky zavolá mountFeedBrowser(el, {}) a pri unmount ju ukončí;
//   plus pridať <link rel="stylesheet" href="/static/feed_browser.css"> do index.html.
//   Žiadny polling/SSE v tomto reze; obnova je len ručným tlačidlom Obnoviť.
