// Host contract: full GET /api/tree?bk=<wire name>, {now, version, events}.
// No conditional GET or cache; detail uses the exact bookmaker/source/fixture triple.
import { api, btn, bookInfo, fmt, h, render } from "./core.js";
import { renderEventDiagnostic } from "./event_diag.js";
import { FEED_BOOKS } from "./feed_browser.js";

export function cataloguePath(bookmaker) {
  if (!FEED_BOOKS.includes(bookmaker)) throw new TypeError("Unknown bookmaker");
  return `/api/tree?bk=${encodeURIComponent(bookmaker)}`;
}

export function catalogueRows(data, search = "") {
  if (!Array.isArray(data?.events)) throw new TypeError("Missing catalogue events");
  const query = search.trim().toLocaleLowerCase("sk");
  return data.events.filter((row) => {
    if (typeof row?.src !== "string" || !row.src || typeof row.id !== "string" || !row.id)
      throw new TypeError("Missing catalogue event identity");
    return !query || [row.name, row.home, row.away, row.comp, row.sport, row.id]
      .some((value) => typeof value === "string" && value.toLocaleLowerCase("sk").includes(query));
  });
}

export function mountCatalogue(root, { fetchGet = (path) => api.get(path), bookmaker = FEED_BOOKS[0], operator = false } = {}) {
  const book = h("select", { class: "select", "aria-label": "Stávkovka" },
    FEED_BOOKS.map((key) => h("option", { value: key }, bookInfo(key).name)));
  book.value = FEED_BOOKS.includes(bookmaker) ? bookmaker : FEED_BOOKS[0];
  const search = h("input", { class: "input", type: "search", "aria-label": "Hľadať zápas", placeholder: "Zápas, súťaž, šport alebo ID" });
  const list = h("div");
  const detail = h("div", { hidden: true });
  const view = h("section", { class: "card card-pad" }, h("h2", "Katalóg zápasov"),
    h("p", { class: "muted" }, "Zápasy evidované Inšpektorom vrátane zápasov bez nedávnej zmeny."),
    h("div", { class: "ax-foot" }, book, search, btn("Obnoviť", { onClick: () => load() })), list, detail);
  root.replaceChildren(view);
  let seq = 0, selected = 0, catalogue = null, limit = 50;

  function paint() {
    if (!catalogue) return;
    const rows = catalogueRows(catalogue, search.value);
    render(list, h("p", { class: "muted", role: "status" }, rows.length ? `${rows.length} zápasov` : "Žiadne zápasy pre tento výber."),
      h("div", { class: "ad-diag-list" }, rows.slice(0, limit).map((row) => h("div", { class: "card card-pad" },
        btn(row.name || [row.home, row.away].filter(Boolean).join(" – ") || row.id, { onClick: () => open(row) }),
        h("p", { class: "muted small" }, [row.comp, row.sport, row.start ? fmt.dateTime(row.start) : null,
          row.live ? "Naživo" : null, row.removed != null ? "Odstránený z ponuky" : null, row.src].filter(Boolean).join(" · "))))),
      rows.length > limit ? btn("Zobraziť ďalšie zápasy", { onClick: () => { limit += 50; paint(); } }) : null);
  }
  function close() {
    selected++;
    detail.hidden = true;
    render(detail);
  }
  async function open(row) {
    const request = ++selected;
    const options = { bookmaker: book.value, source: row.src, fixtureId: row.id, get: fetchGet, operator };
    const result = h("div", { role: "status" }, "Načítavam detail…");
    detail.hidden = false;
    render(detail, btn("Zavrieť detail", { onClick: close }), result);
    detail.querySelector("button").focus();
    try {
      const content = await renderEventDiagnostic({ ...options, onRetry: () => open(row) });
      if (request === selected) render(result, content);
    } catch {
      if (request === selected) render(result, h("p", { role: "alert" }, "Detail zápasu sa nepodarilo zobraziť."),
        btn("Skúsiť znova", { onClick: () => open(row) }));
    }
  }
  async function load() {
    const request = ++seq;
    close();
    catalogue = null;
    limit = 50;
    render(list, h("p", { role: "status" }, "Načítavam katalóg…"));
    try {
      const data = await fetchGet(cataloguePath(book.value));
      catalogueRows(data);
      if (request !== seq) return;
      catalogue = data;
      paint();
    } catch {
      if (request === seq) render(list, h("p", { role: "alert" }, "Katalóg sa nepodarilo načítať."));
    }
  }
  book.addEventListener("change", load);
  search.addEventListener("input", () => { limit = 50; paint(); });
  load();
  return () => { seq++; close(); view.remove(); };
}
