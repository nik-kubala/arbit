// Shell: záhlavie (Arbitráž | BetTracker | Administrácia), hash smerovanie, načítanie stránkových modulov.
// Modul stránky: `export async function mount(root, ctx)` → `{ unmount?() }`. ctx = { route, shared }.
import { h, api, shared, parseRoute, go, setLogos, toast, emptyState, ico, render } from "./core.js";

const app = document.getElementById("app");
let current = null;     // {unmount}
let seq = 0;            // ochrana pred dobehnutím starého importu po rýchlej zmene stránky

const modules = {
  arbitraz: () => import("./arbitrage.js"),
  bettracker: () => import("./bettracker.js"),
  admin: () => import("./admin.js"),
};

function topbar(route, meta) {
  const inAdmin = route.area === "admin";
  const mode = meta && (route.area !== "admin" || meta.mode === "mock")
    ? h("span", { class: "mode-pill mock", title: "Údaje sú ukážkové a vygenerované. Nič sa nezapisuje do produkcie." }, h("span", { class: "long" }, "Ukážkové dáta"), h("span", { class: "short" }, "Mock"))
    : meta ? h("span", { class: "mode-pill live", title: "Administrácia číta produkciu iba na čítanie." }, "Produkcia · len čítanie") : null;
  return h("header", { class: "topbar" },
    h("a", { class: "brand", href: "#/arbitraz" }, h("span", { class: "mark" }, ico("trend", { size: 16 })), h("span", { class: "bn" }, "Surebet")),
    inAdmin ? h("span", { class: "pill info" }, ico("gear", { size: 13 }), "Administrácia") : h("nav", { class: "tabs", "aria-label": "Hlavná navigácia" },
      h("a", { class: `tab ${route.area === "arbitraz" ? "on" : ""}`, href: "#/arbitraz" }, ico("trend", { size: 16 }), "Arbitráž"),
      h("a", { class: `tab ${route.area === "bettracker" ? "on" : ""}`, href: "#/bettracker" }, ico("ticket", { size: 16 }), "BetTracker")),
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
  const main = h("main", { class: `main ${route.area === "arbitraz" ? "fill" : ""}`, id: "main" });
  render(app, h("div", { class: "shell" }, topbar(route, meta), main));
  main.append(h("div", { class: "page" }, emptyState("Načítavam…", "", "refresh")));
  try {
    const mod = await modules[route.area]();
    if (mine !== seq) return;
    main.replaceChildren();
    current = (await mod.mount(main, { route, shared })) || null;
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
