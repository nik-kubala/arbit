// Shell: záhlavie (Arbitráž | BetTracker | Administrácia), hash smerovanie, načítanie stránkových modulov.
// Modul stránky: `export async function mount(root, ctx)` → `{ unmount?() }`. ctx = { route, shared }.
import { h, api, shared, parseRoute, go, setLogos, toast, emptyState, ico, render } from "./core.js";

const operator = document.querySelector('meta[name="surebet-operator"]')?.content === "enabled";

const app = document.getElementById("app");
let current = null;     // {unmount}
let seq = 0;            // ochrana pred dobehnutím starého importu po rýchlej zmene stránky
const outageHost = operator ? h("div", { class: "operator-outages" }) : null;
let stopOutages;

const modules = {
  arbitraz: () => import("./arbitrage.js"),
  archiv: () => import("./archive.js"),
  bettracker: () => import("./bettracker.js"),
  admin: () => import("./admin.js"),
};

function topbar(route, meta) {
  const inAdmin = route.area === "admin";
  const mode = operator ? h("span", { class: "mode-pill live" }, "Operátorský režim") : meta?.mode === "mock"
    ? h("span", { class: "mode-pill mock", title: "Údaje sú ukážkové. Nič sa nezapisuje do produkcie." }, "Ukážkové dáta")
    : meta?.mode === "production" ? h("span", { class: "mode-pill live", title: "Archív a administrácia len na čítanie; zápisy iba do osobného ledgeru." }, "Produkcia")
    : meta?.mode === "upstream" ? h("span", { class: "mode-pill live" }, "Len na čítanie")
      : meta?.mode === "tracker" ? h("span", { class: "mode-pill live" }, "Osobný BetTracker") : null;
  return h("header", { class: "topbar" },
    h("a", { class: "brand", href: "#/arbitraz" }, h("span", { class: "mark" }, ico("trend", { size: 16 })), h("span", { class: "bn" }, "Surebet")),
    inAdmin ? h("span", { class: "pill info" }, ico("gear", { size: 13 }), "Administrácia") : h("nav", { class: "tabs", "aria-label": "Hlavná navigácia" },
      h("a", { class: `tab ${route.area === "arbitraz" ? "on" : ""}`, href: "#/arbitraz" }, ico("trend", { size: 16 }), "Arbitráž"),
      !operator && meta?.mode !== "upstream" ? h("a", { class: `tab ${route.area === "bettracker" ? "on" : ""}`, href: "#/bettracker" }, ico("ticket", { size: 16 }), "BetTracker") : null),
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
  const withArchive = operator || meta?.mode === "upstream" || meta?.mode === "production";
  const archive = route.area === "arbitraz" && route.page === "archiv" && withArchive;
  const main = h("main", { class: `main ${route.area === "arbitraz" ? "fill" : ""}`, id: "main" });
  const views = route.area === "arbitraz" && withArchive
    ? h("nav", { class: "tabs arb-tabs", "aria-label": "Zobrazenie arbitráže" },
      h("a", { class: `tab ${archive ? "" : "on"}`, href: "#/arbitraz" }, "Aktuálne"),
      h("a", { class: `tab ${archive ? "on" : ""}`, href: "#/arbitraz/archiv" }, "Archív")) : null;
  render(app, h("div", { class: `shell${views ? " has-arb-tabs" : ""}${operator ? " operator-shell" : ""}` },
    topbar(route, meta), outageHost, views, main));
  if (route.area === "bettracker" && (operator || meta?.mode === "upstream")) {
    main.append(emptyState("BetTracker nie je dostupný", "Záznamy sa vedú v osobnom BetTrackeri.", "shield"));
    return;
  }
  main.append(h("div", { class: "page" }, emptyState("Načítavam…", "", "refresh")));
  try {
    const mod = await modules[archive ? "archiv" : route.area]();
    if (mine !== seq) return;
    main.replaceChildren();
    const mounted = archive ? { unmount: mod.mountArchive(main) } : await mod.mount(main, { route, shared, operator });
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
  if (outageHost) {
    const script = h("script", { src: "/proxy.js" });
    const mountOutages = () => { stopOutages ??= window.mountOutageBanner?.(outageHost); };
    script.onload = mountOutages;
    document.head.append(script);
    window.addEventListener("pagehide", () => { stopOutages?.(); stopOutages = null; });
    window.addEventListener("pageshow", () => { if (window.mountOutageBanner) mountOutages(); });
  }
  if (!location.hash) go("arbitraz");
  show();
}
boot();
