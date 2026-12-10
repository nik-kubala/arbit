// Shell: záhlavie (Arbitráž | BetTracker | Administrácia), hash smerovanie, načítanie stránkových modulov.
// Modul stránky: `export async function mount(root, ctx)` → `{ unmount?() }`. ctx = { route, shared }.
import { h, api, shared, parseRoute, go, setLogos, toast, emptyState, ico, render } from "./core.js";

const app = document.getElementById("app");
let current = null;     // {unmount}
let seq = 0;            // ochrana pred dobehnutím starého importu po rýchlej zmene stránky

const modules = {
  arbitraz: () => import("./arbitrage.js"),
  archiv: () => import("./archive.js"),
  bettracker: () => import("./bettracker.js"),
  admin: () => import("./admin.js"),
};

function topbar(route, meta) {
  const inAdmin = route.area === "admin";
  const mode = meta?.mode === "mock"
    ? h("span", { class: "mode-pill mock", title: "Údaje sú ukážkové. Nič sa nezapisuje do produkcie." }, "Ukážkové dáta")
    : meta?.mode === "production" ? h("span", { class: "mode-pill live", title: "Archív a administrácia len na čítanie; zápisy iba do osobného ledgeru." }, "Produkcia")
    : meta?.mode === "upstream" ? h("span", { class: "mode-pill live" }, "Len na čítanie")
      : meta?.mode === "tracker" ? h("span", { class: "mode-pill live" }, "Osobný BetTracker") : null;
  return h("header", { class: "topbar" },
    h("a", { class: "brand", href: "#/arbitraz" }, h("span", { class: "mark" }, ico("trend", { size: 16 })), h("span", { class: "bn" }, "Surebet")),
    inAdmin ? h("span", { class: "pill info" }, ico("gear", { size: 13 }), "Administrácia") : h("nav", { class: "tabs", "aria-label": "Hlavná navigácia" },
      h("a", { class: `tab ${route.area === "arbitraz" ? "on" : ""}`, href: "#/arbitraz" }, ico("trend", { size: 16 }), "Arbitráž"),
      meta?.mode !== "upstream" ? h("a", { class: `tab ${route.area === "bettracker" ? "on" : ""}`, href: "#/bettracker" }, ico("ticket", { size: 16 }), "BetTracker") : null),
    h("div", { class: "top-spacer" }),
    mode,
    inAdmin
      ? h("a", { class: "btn", href: "#/arbitraz" }, ico("left", { size: 16 }), "Späť do aplikácie")
      : h("a", { class: "btn ghost", href: "#/admin/prehlad", title: "Prevádzka, stávkovky a diagnostika" }, ico("gear", { size: 16 }), "Administrácia"));
}

async function show() {
  const route = parseRoute();
  const mine = ++seq;
  current?.unmount?.();
  current = null;
  const meta = shared.get().meta;
  const archive = route.area === "arbitraz" && route.page === "archiv" && (meta?.mode === "upstream" || meta?.mode === "production");
  const main = h("main", { class: `main ${route.area === "arbitraz" ? "fill" : ""}`, id: "main" });
  const views = route.area === "arbitraz" && (meta?.mode === "upstream" || meta?.mode === "production")
    ? h("nav", { class: "tabs arb-tabs", "aria-label": "Zobrazenie arbitráže" },
      h("a", { class: `tab ${archive ? "" : "on"}`, href: "#/arbitraz" }, "Aktuálne"),
      h("a", { class: `tab ${archive ? "on" : ""}`, href: "#/arbitraz/archiv" }, "Archív")) : null;
  render(app, h("div", { class: views ? "shell has-arb-tabs" : "shell" }, topbar(route, meta), views, main));
  if (route.area === "bettracker" && meta?.mode === "upstream") {
    main.append(emptyState("BetTracker nie je dostupný", "Tento panel má len prístup na čítanie. Záznamy sa vedú v osobnom BetTrackeri.", "shield"));
    return;
  }
  main.append(h("div", { class: "page" }, emptyState("Načítavam…", "", "refresh")));
  try {
    const mod = await modules[archive ? "archiv" : route.area]();
    if (mine !== seq) return;
    main.replaceChildren();
    const mounted = archive ? { unmount: mod.mountArchive(main) } : await mod.mount(main, { route, shared });
    if (mine !== seq) { mounted?.unmount?.(); return; }
    current = mounted || null;
  } catch (e) {
    if (mine !== seq) return;
    console.error(e);
    main.replaceChildren(h("div", { class: "page" }, emptyState("Stránku sa nepodarilo načítať", String(e?.message || e), "warn")));
  }
}

async function boot() {
  try {
    const meta = await api.get("/api/app/meta");
    setLogos(meta.logos);
    shared.set({ meta });
  } catch (e) {
    toast("Server nie je dostupný", "error");
  }
  window.addEventListener("hashchange", show);
  if (!location.hash) go("arbitraz");
  show();
}
boot();
