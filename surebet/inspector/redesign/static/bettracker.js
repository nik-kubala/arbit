// BetTracker: evidencia stávok, zostatky, zisk a výkonnosť. Nikdy nevkladá stávky u stávkovky.
import { h, render, api, fmt, bookBadge, bookInfo, BOOK_ORDER, sportInfo, ico, btn, openModal, toast, emptyState, skeleton, debounce, clear } from "./core.js";
import { lineChart, barChart, donut } from "./charts.js";
import { selectionLabel } from "./current_model.js";
import { summary, balanceTotal, cumulativeSeries, byBook, bySport, weekSeries, monthSeries, calendarMonth, filterBets, settleProjection, startTs } from "./bettracker_stats.js";

const FILTERS = [
  ["all", "Všetky"], ["pending", "Čakajúce"], ["settled", "Vyhodnotené"],
  ["won", "Výhra"], ["lost", "Prehra"], ["void", "Vrátené"],
];
const RESULT_META = {
  won: ["Výhra", "ok"], lost: ["Prehra", "bad"], void: ["Vrátené", "warn"], even: ["Nula", ""],
};
const LOG_KIND = { manual: "Ručná úprava", reserve: "Rezervácia", settle: "Vyhodnotenie", cancel: "Zrušenie" };
const MONTHS_SK = ["január", "február", "marec", "apríl", "máj", "jún", "júl", "august", "september", "október", "november", "december"];
const COLORS = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)"];

const money = (v, sign = false) => fmt.eur(v, { sign });
const profitCls = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const betTitle = (b) => b.opportunity?.label || `${b.opportunity?.home || ""} – ${b.opportunity?.away || ""}`.trim() || b.id;
const isDemo = (b) => b.source === "preview-demo";

function resultPill(b) {
  if (b.status === "pending") return h("span", { class: "pill warn" }, ico("clock", { size: 12 }), "Čakajúca");
  if (b.status === "cancelled") return h("span", { class: "pill" }, "Zrušená");
  const meta = RESULT_META[b.result] || ["Vyhodnotená", ""];
  return h("span", { class: `pill ${meta[1]}` }, meta[0]);
}

function legRows(b, { interactive = false, results = null, onResult = null } = {}) {
  return (b.legs || []).map((leg, i) => {
    const book = bookInfo(leg.book);
    const actual = leg.actual_payout_eur == null ? "–" : money(Number(leg.actual_payout_eur));
    const res = results ? results[i] : leg.result;
    const resLabel = res === "won" ? "Vyhrala" : res === "lost" ? "Prehrala" : res === "void" ? "Vrátené" : "—";
    const cells = [
      h("span", { class: "bt-leg-book" }, bookBadge(leg.book, { size: "sm" }),
        h("span", { class: "bt-leg-name" }, leg.selection_name || leg.bet_label || selectionLabel(leg.outcome, b.opportunity?.raw?.canonical_market) || "—")),
      h("span", { class: "bt-leg-market muted" }, leg.market_name || b.opportunity?.label || b.opportunity?.market || "—"),
      h("span", { class: "num" }, fmt.odds(Number(leg.price))),
      h("span", { class: "num r" }, money(Number(leg.stake_eur))),
      h("span", { class: "num r" }, money(Number(leg.payout_eur))),
    ];
    if (interactive) {
      cells.push(h("span", { class: "bt-leg-result" },
        h("select", {
          class: "select bt-result-select", "aria-label": `Výsledok výberu ${i + 1}`,
          onchange: (e) => onResult && onResult(i, e.target.value),
        },
          h("option", { value: "", selected: !res }, "Vyber výsledok"),
          h("option", { value: "won", selected: res === "won" }, "Výhra"),
          h("option", { value: "lost", selected: res === "lost" }, "Prehra"),
          h("option", { value: "void", selected: res === "void" }, "Vrátené"))));
    } else if (b.status !== "pending") {
      cells.push(h("span", { class: "num r" }, actual), h("span", { class: `bt-leg-res ${res === "won" ? "pos" : res === "lost" ? "neg" : ""}` }, resLabel));
    }
    return h("div", { class: "bt-leg" }, ...cells);
  });
}

function statCard(label, value, sub, icon, extra = null) {
  return h("div", { class: "card card-pad bt-stat" },
    h("div", { class: "bt-stat-top" }, h("span", { class: "bt-stat-label" }, label), ico(icon, { size: 16 })),
    h("div", { class: `bt-stat-value num ${profitCls(typeof value === "number" ? value : NaN)}` }, value),
    sub ? h("div", { class: "bt-stat-sub muted" }, sub) : null,
    extra);
}

export async function mount(root, ctx) {
  const shared = ctx.shared;
  let bets = null;
  let balances = null;
  let log = [];
  let loadError = null;
  let filter = "all";
  let query = "";
  let weekOffset = 0;
  const nowDate = new Date();
  let calYear = nowDate.getFullYear();
  let calMonth = nowDate.getMonth();
  let mounted = true;
  const onQuery = debounce((v) => {
    const active = root.querySelector(".bt-search input") === document.activeElement;
    query = v;
    paint();
    if (active) root.querySelector(".bt-search input")?.focus({ preventScroll: true });
  }, 160);
  const titleOf = b => ctx.personal && b.opportunity?.home && b.opportunity?.away
    ? `${b.opportunity.home} – ${b.opportunity.away}` : betTitle(b);

  function applyShared(data) {
    bets = data.bets ?? bets;
    if (data.balances) { balances = data.balances.balances ?? data.balances; log = data.balances.log ?? log; }
    shared.set({ bets, balances });
  }

  async function load() {
    try {
      const [b, bal] = await Promise.all([api.get("/api/app/bets"), api.get("/api/app/balances")]);
      if (!mounted) return;
      bets = b.bets || [];
      balances = bal.balances || {};
      log = bal.log || [];
      loadError = null;
      shared.set({ bets, balances });
    } catch (e) {
      loadError = e;
    }
    if (mounted) paint();
  }

  function openDetail(bet) {
    const received = bet.status === "settled" ? money(Number(bet.actual_profit_eur), true) : "—";
    const body = h("div", { class: "bt-detail" },
      h("div", { class: "bt-detail-head" },
        resultPill(bet),
        isDemo(bet) ? h("span", { class: "pill warn" }, "Ukážka") : null,
        !ctx.personal && h("span", { class: "muted num" }, bet.id)),
      h("h4", { class: "bt-detail-title" }, titleOf(bet)),
      h("div", { class: "muted" }, sportInfo(bet.opportunity?.sport).label,
        bet.opportunity?.league ? ` · ${bet.opportunity.league}` : "",
        bet.opportunity?.market ? ` · ${bet.opportunity.market}` : ""),
      h("div", { class: `bt-legs-head ${bet.status === "pending" ? "bt-head-pending" : "bt-head-settled"}` }, h("span", "Výber"), h("span", "Trh"), h("span", "Kurz"), h("span", { class: "r" }, "Vklad"), h("span", { class: "r" }, "Výplata"), bet.status === "pending" ? null : [h("span", { class: "r" }, "Skutočná"), h("span", "Výsledok")]),
      h("div", { class: "bt-legs" }, ...legRows(bet)),
      h("dl", { class: "kv bt-kv" },
        h("dt", "Celkový vklad"), h("dd", { class: "num" }, money(Number(bet.total_stake_eur))),
        h("dt", "Očakávaný zisk"), h("dd", { class: "num" }, money(Number(bet.expected_profit_eur), true)),
        bet.status === "settled" ? [h("dt", "Skutočný zisk"), h("dd", { class: `num ${profitCls(Number(bet.actual_profit_eur))}` }, received)] : null,
        h("dt", "Pridané"), h("dd", fmt.dateTime(Number(bet.created_at))),
        bet.settled_at ? [h("dt", "Vyhodnotené"), h("dd", fmt.dateTime(Number(bet.settled_at)))] : null,
        !ctx.personal && [h("dt", "Zdroj"), h("dd", isDemo(bet) ? "Ukážkové dáta (preview-demo)" : (bet.source || "preview"))]),
      !ctx.personal && bet.opportunity ? h("details", { class: "bt-snapshot" },
        h("summary", "Pôvodný snapshot príležitosti"),
        h("pre", JSON.stringify(bet.opportunity, null, 2))) : null);
    const actions = [];
    if (bet.status === "pending") {
      actions.push(btn("Vyhodnotiť", { icon: "check", cls: "primary", onClick: () => { modal.close(); openSettle(bet); } }));
      actions.push(btn("Zrušiť záznam", { icon: "x", cls: "danger", onClick: async () => {
        if (!confirm("Naozaj zrušiť tento čakajúci záznam? Rezervácia sa uvoľní.")) return;
        try {
          const r = await api.post(`/api/app/bets/${bet.id}/cancel`, {});
          applyShared({ bets: null, balances: r.balances });
          modal.close();
          toast("Záznam zrušený, rezervácia uvoľnená.", "ok");
          await load();
        } catch (e) { toast(`Zrušenie zlyhalo: ${e?.body?.message || e?.message || e}`, "error"); }
      } }));
    }
    const modal = openModal({ title: "Detail stávky", body, actions, wide: true });
  }

  function openSettle(bet) {
    const results = (bet.legs || []).map(() => "");
    const impact = h("div", { class: "bt-impact" });
    const confirmBox = h("label", { class: "bt-confirm" },
      h("input", { type: "checkbox", id: "bt-confirm-check" }),
      h("span", "Výsledok potvrdzujem ručne"));
    const submitBtn = btn("Vyhodnotiť stávku", { icon: "check", cls: "primary", disabled: true, onClick: async () => {
      try {
        const r = await api.post(`/api/app/bets/${bet.id}/settle`, {
          legs: results.map((result) => ({ result })), confirmed: true,
        });
        applyShared({ bets: null, balances: r.balances });
        modal.close();
        toast("Stávka vyhodnotená, zostatky aktualizované.", "ok");
        await load();
      } catch (e) { toast(`Vyhodnotenie zlyhalo: ${e?.body?.message || e?.message || e}`, "error"); }
    } });
    function refreshImpact() {
      const ready = results.every(Boolean);
      confirmBox.querySelector("input").disabled = !ready;
      if (!ready) {
        confirmBox.querySelector("input").checked = false;
        submitBtn.disabled = true;
      } else {
        submitBtn.disabled = !confirmBox.querySelector("input").checked;
      }
      render(impact,
        h("div", { class: "bt-impact-title" }, "Náhľad dopadu"),
        ready ? impactRows(bet, results) : h("p", { class: "muted" }, "Pred potvrdením zadajte výsledok každého výberu."));
    }
    function impactRows(b, res) {
      const proj = settleProjection(b, res);
      const rows = proj.perBook.map((row) => {
        const bal = balances?.[row.book];
        const after = bal ? bal.available_eur + row.released + row.delta : null;
        return h("div", { class: "bt-impact-row" },
          bookBadge(row.book, { size: "sm" }),
          h("span", { class: "num" }, `${money((bal?.available_eur ?? 0), false)} → ${money(after)}`),
          h("span", { class: `num ${profitCls(row.delta)}` }, money(row.delta, true)));
      });
      return h("div", null, ...rows,
        h("div", { class: "bt-impact-total" },
          h("span", "Skutočný zisk"), h("span", { class: `num ${profitCls(proj.profit)}` }, money(proj.profit, true)), h("span", { class: "pill" }, RESULT_META[proj.result]?.[0] || proj.result)));
    }
    confirmBox.querySelector("input").addEventListener("change", (e) => { submitBtn.disabled = !e.target.checked; });
    const body = h("div", { class: "bt-settle" },
      h("p", { class: "muted" }, "Zadajte výsledok každého výberu a potvrďte zmenu zostatkov."),
      h("div", { class: "bt-legs-head" }, h("span", "Výber"), h("span", "Trh"), h("span", "Kurz"), h("span", { class: "r" }, "Vklad"), h("span", { class: "r" }, "Výplata"), h("span", "Výsledok")),
      h("div", { class: "bt-legs" }, ...legRows(bet, {
        interactive: true, results,
        onResult: (i, v) => { results[i] = v; refreshImpact(); },
      })),
      impact,
      confirmBox,
      h("p", { class: "muted bt-note" }, "BetTracker nikdy nevkladá stávky u stávkovky. Eviduje len záznam a ručné zostatky."));
    const modal = openModal({ title: "Vyhodnotiť čakajúcu stávku", body, actions: [submitBtn], wide: true });
    refreshImpact();
  }

  function openEditBalance(book) {
    const bal = balances?.[book] || { available_eur: 0 };
    const input = h("input", { class: "input num", type: "number", min: "0", step: "0.01", value: String(bal.available_eur ?? 0), "aria-label": "Dostupný zostatok (€)" });
    const note = h("input", { class: "input", type: "text", placeholder: "Poznámka (voliteľné)", "aria-label": "Poznámka" });
    const body = h("div", { class: "bt-edit-bal" },
      h("div", { class: "bt-edit-head" }, bookBadge(book, { size: "lg" }), h("div", null, h("strong", bookInfo(book).name), h("div", { class: "muted" }, `Rezervované: ${money(Number(bal.reserved_eur) || 0)}`))),
      h("label", { class: "field" }, h("span", { class: "lbl" }, "Voľný zostatok (€)"), input),
      h("label", { class: "field" }, h("span", { class: "lbl" }, "Poznámka"), note),
      h("p", { class: "muted" }, "Zostatok zadávaš ručne. Rezervácie z čakajúcich záznamov zostávajú nedotknuté."));
    const save = btn("Uložiť zostatok", { icon: "check", cls: "primary", onClick: async () => {
      const value = Number(input.value);
      if (!input.value || !input.validity.valid) { toast("Zadajte nezápornú sumu na centy.", "error"); return; }
      try {
        const r = await api.put(`/api/app/balances/${book}`, { available_eur: value, note: note.value.trim() || undefined });
        applyShared({ bets: null, balances: r });
        modal.close();
        toast("Zostatok aktualizovaný.", "ok");
        await load();
      } catch (e) { toast(`Uloženie zlyhalo: ${e?.body?.message || e?.message || e}`, "error"); }
    } });
    const modal = openModal({ title: "Upraviť zostatok", body, actions: [save] });
    setTimeout(() => input.focus(), 30);
  }

  function paint() {
    if (!mounted) return;
    if (loadError) {
      render(root, h("div", { class: "page bt-page" },
        emptyState("BetTracker sa nepodarilo načítať", "Skontroluj, či beží preview server, a skús to znova.", "warn"),
        h("div", { class: "bt-center" }, btn("Skúsiť znova", { icon: "refresh", onClick: load }))));
      return;
    }
    if (bets == null || balances == null) {
      render(root, h("div", { class: "page bt-page" }, skeleton(6)));
      return;
    }
    const nowSec = Date.now() / 1000;
    const sum = summary(bets, nowSec);
    const totals = balanceTotal(balances);
    const cum = cumulativeSeries(bets);
    const byB = byBook(bets);
    const byS = bySport(bets);
    const wk = weekSeries(bets, weekOffset, nowSec);
    const months = monthSeries(bets, nowSec);
    const cal = calendarMonth(bets, calYear, calMonth);
    const shown = filterBets(bets, { filter, query });
    const hasBets = bets.length > 0;

    const cards = h("section", { class: "bt-cards", "aria-label": "Súhrn" },
      statCard("Celkový zisk", money(sum.totalProfit, true), `Vyhodnotené: ${fmt.num(sum.settledCount)} · obrat ${money(sum.turnover)}`, "trend"),
      statCard("Celkové ROI", sum.roi == null ? "–" : fmt.pct(sum.roi), sum.roi == null ? "Zatiaľ bez vyhodnotených stávok" : "zisk / obrat vyhodnotených", "chart"),
      statCard("Zisk – posledných 30 dní", money(sum.profit30, true), `${money(sum.profit7, true)} za 7 dní`, "calendar"),
      statCard("Čakajúce stávky", fmt.num(sum.pendingCount), `vklady ${money(sum.pendingStake)}`, "clock"),
      statCard("Zostatok na účtoch", money(totals.balance), `voľné ${money(totals.available)} · rezervované ${money(totals.reserved)}`, "wallet"));

    const bars = { width: 380, height: 190, yFmt: y => money(y) };
    const span = cum.length ? cum.at(-1)[0] - cum[0][0] : 0;
    const width = Math.min(800, Math.max(320, root.clientWidth - 50));
    const profitChart = h("section", { class: "card card-pad bt-span8" },
      h("div", { class: "bt-card-head" }, h("div", null, h("h3", "Vývoj zisku"), h("div", { class: "sub" }, "Kumulatívny zisk podľa dňa začiatku zápasu")),
        h("span", { class: `pill ${sum.totalProfit >= 0 ? "ok" : "bad"}` }, money(sum.totalProfit, true))),
      cum.length && !span ? barChart([{ label: fmt.dayLabel(cum[0][0] / 1000, nowSec), value: sum.totalProfit }], { ...bars, width, height: 230 })
      : cum.length ? lineChart([{ name: "Kumulatívny zisk", color: "var(--c2)", points: cum, area: true }], {
        width, height: 230, zero: true, xTicks: Math.min(5, Math.floor(width / 90), Math.max(2, Math.floor(span / 86400000) + 1)),
        xFmt: (x) => span < 86400000 ? new Date(x).toLocaleTimeString("sk-SK", { hour: "2-digit", minute: "2-digit" }) : fmt.dayLabel(x / 1000, nowSec),
        yFmt: (y) => money(y),
      }) : emptyState("Zatiaľ bez vyhodnotených stávok", "Po vyhodnotení prvej stávky sa tu zobrazí vývoj zisku.", "chart"));

    const donutParts = byB.map((r, i) => ({ label: bookInfo(r.book).name, value: r.turnover, color: COLORS[i % COLORS.length] }));
    const byBookCard = h("section", { class: "card card-pad bt-span4" },
      h("div", { class: "bt-card-head" }, h("div", null, h("h3", "Podľa stávkovky"), h("div", { class: "sub" }, "Podiel na obrate · zisk a ROI"))),
      byB.length ? h("div", { class: "bt-donut-row" },
        donut(donutParts, { size: 132, center: money(sum.turnover) }),
        h("div", { class: "bt-legend" }, ...byB.map((r, i) => h("div", { class: "bt-legend-row" },
          h("span", { class: "bt-swatch", style: { background: COLORS[i % COLORS.length] } }),
          bookBadge(r.book, { size: "sm" }),
          h("span", { class: `num ${profitCls(r.profit)}` }, money(r.profit, true)),
          h("span", { class: "muted num" }, r.roi == null ? "" : fmt.pct(r.roi))))))
        : h("p", { class: "muted" }, "Zatiaľ bez dát."));

    const bySportCard = h("section", { class: "card card-pad bt-span4" },
      h("div", { class: "bt-card-head" }, h("div", null, h("h3", "Podľa športu / typu"), h("div", { class: "sub" }, "Zisk vyhodnotených záznamov"))),
      byS.length ? barChart(byS.slice(0, 6).map((r) => ({ label: sportInfo(r.sport).label, value: r.profit })), bars)
        : h("p", { class: "muted" }, "Zatiaľ bez dát."),
      byS.length ? h("div", { class: "bt-mini-list" }, ...byS.slice(0, 4).map((r) => h("div", { class: "bt-mini-row" },
        ico(sportInfo(r.sport).icon, { size: 16 }), h("span", sportInfo(r.sport).label), h("span", { class: "muted" }, r.market || ""), h("span", { class: `num ${profitCls(r.profit)}` }, money(r.profit, true))))) : null);

    const fmtDate = (d) => `${d.getDate()}. ${d.getMonth() + 1}.`;
    const weekEnd = new Date(wk.monday.getFullYear(), wk.monday.getMonth(), wk.monday.getDate() + 6);
    const weekCard = h("section", { class: "card card-pad bt-span4" },
      h("div", { class: "bt-card-head" },
        h("div", null, h("h3", "Týždeň"), h("div", { class: "sub" }, `${fmtDate(wk.monday)} – ${fmtDate(weekEnd)}`)),
        h("div", { class: "bt-nav" },
          btn("", { icon: "left", cls: "sm", title: "Predchádzajúci týždeň", onClick: () => { weekOffset -= 1; paint(); } }),
          weekOffset !== 0 ? btn("Dnes", { cls: "sm ghost", onClick: () => { weekOffset = 0; paint(); } }) : null,
          btn("", { icon: "right", cls: "sm", title: "Nasledujúci týždeň", onClick: () => { weekOffset += 1; paint(); } }))),
      barChart(wk.bars.map((b) => ({ label: b.label, value: b.value })), bars),
      h("div", { class: "bt-week-total" }, h("span", "Spolu"), h("span", { class: `num ${profitCls(wk.bars.reduce((s, b) => s + b.value, 0))}` }, money(wk.bars.reduce((s, b) => s + b.value, 0), true))));

    const monthCard = h("section", { class: "card card-pad bt-span4" },
      h("div", { class: "bt-card-head" }, h("div", null, h("h3", "Mesiace"), h("div", { class: "sub" }, "Zisk podľa mesiaca začiatku zápasu"))),
      months.length ? barChart(months.map((m) => ({ label: m.label.split(" ")[0], value: m.value })), bars)
        : h("p", { class: "muted" }, "Zatiaľ bez dát."));

    const dayResult = h("output", { class: "bt-day-result" });
    const calCells = cal.cells.map((c, i) => {
      if (!c) return h("div", { class: "bt-cal-cell bt-cal-empty" });
      const cls = c.profit == null ? "" : c.profit > 0 ? "bt-pos" : c.profit < 0 ? "bt-neg" : "bt-zero";
      const label = `${c.day}. ${MONTHS_SK[calMonth]}: ${money(c.profit, true)}`;
      return h(c.profit == null ? "div" : "button", { class: `bt-cal-cell ${cls}`,
        ...(c.profit == null ? {} : { "aria-label": label, onclick: () => { dayResult.textContent = label; } }) },
        h("span", { class: "bt-cal-day" }, String(c.day)),
        c.profit != null ? h("span", { class: "bt-cal-val num" }, money(c.profit, true)) : null);
    });
    const calCard = h("section", { class: "card card-pad bt-span8" },
      h("div", { class: "bt-card-head" },
        h("div", null, h("h3", "Kalendár"), h("div", { class: "sub" }, "Denný zisk / strata podľa začiatku zápasu")),
        h("div", { class: "bt-nav" },
          btn("", { icon: "left", cls: "sm", title: "Predchádzajúci mesiac", onClick: () => { calMonth -= 1; if (calMonth < 0) { calMonth = 11; calYear -= 1; } paint(); } }),
          h("span", { class: "bt-cal-title" }, `${MONTHS_SK[calMonth]} ${calYear}`),
          btn("", { icon: "right", cls: "sm", title: "Nasledujúci mesiac", onClick: () => { calMonth += 1; if (calMonth > 11) { calMonth = 0; calYear += 1; } paint(); } }))),
      h("div", { class: "bt-cal-dow" }, ...["Po", "Ut", "St", "Št", "Pi", "So", "Ne"].map((d) => h("span", d))),
      h("div", { class: "bt-cal-grid" }, ...calCells),
      dayResult,
      h("div", { class: "bt-cal-foot muted" }, "Spolu za mesiac: ", h("span", { class: `num ${profitCls(cal.total)}` }, money(cal.total, true))));

    const balanceRows = BOOK_ORDER.map((book) => {
      const bal = balances[book] || { balance_eur: 0, reserved_eur: 0, available_eur: 0 };
      return h("div", { class: "bt-balance-row" },
        bookBadge(book, { size: "md" }),
        h("div", { class: "bt-balance-nums" },
          h("span", null, h("span", { class: "muted" }, "Zostatok "), h("strong", { class: "num" }, money(Number(bal.balance_eur) || 0))),
          h("span", null, h("span", { class: "muted" }, "Rezervované "), h("span", { class: "num warn" }, money(Number(bal.reserved_eur) || 0))),
          h("span", null, h("span", { class: "muted" }, "Voľné "), h("span", { class: "num pos" }, money(Number(bal.available_eur) || 0)))),
        btn("Upraviť", { icon: "edit", cls: "sm", onClick: () => openEditBalance(book) }));
    });
    const logRows = [...log].slice(0, 12).map((e) => h("div", { class: "bt-log-row" },
      h("span", { class: "muted num" }, fmt.time(Number(e.ts))),
      bookBadge(e.book, { size: "sm" }),
      h("span", LOG_KIND[e.kind] || e.kind),
      h("span", { class: `num ${profitCls(Number(e.delta_eur))}` }, money(Number(e.delta_eur), true)),
      e.note ? h("span", { class: "muted" }, String(e.note)) : null,
      !ctx.personal && e.bet_id ? h("span", { class: "muted num" }, e.bet_id) : null));
    const balancesCard = h("section", { class: "card card-pad bt-span4" },
      h("div", { class: "bt-card-head" }, h("div", null, h("h3", "Zostatky v stávkovkách"), h("div", { class: "sub" }, "Ručné zadanie · bez prihlásenia do účtov"))),
      h("div", { class: "bt-balances" }, ...balanceRows),
      h("h4", { class: "bt-log-title" }, "Posledné pohyby"),
      logRows.length ? h("div", { class: "bt-log" }, ...logRows) : h("p", { class: "muted" }, "Zatiaľ žiadne zmeny."));

    const betRows = shown.map((b) => h("tr", { class: "bt-bet-row", tabindex: "0", onclick: () => openDetail(b), onkeydown: (e) => { if (e.key === "Enter") openDetail(b); } },
      h("td", h("div", { class: "bt-bet-title" }, titleOf(b), isDemo(b) ? h("span", { class: "pill warn bt-demo-pill" }, "Ukážka") : null),
        h("div", { class: "muted bt-bet-sub" }, sportInfo(b.opportunity?.sport).label, b.opportunity?.league ? ` · ${b.opportunity.league}` : "", b.opportunity?.market ? ` · ${b.opportunity.market}` : "")),
      h("td", { class: "num" }, fmt.dateTime(startTs(b))),
      h("td", h("div", { class: "bt-bet-books" }, ...(b.legs || []).map((l) => h("span", { class: "bt-bet-book" }, bookBadge(l.book, { size: "sm" }), h("span", { class: "num" }, fmt.odds(Number(l.price))), h("span", { class: "muted" }, l.selection_name || ""))))),
      h("td", { class: "num r" }, money(Number(b.total_stake_eur))),
      h("td", { class: `num r ${b.status === "settled" ? profitCls(Number(b.actual_profit_eur)) : ""}` }, b.status === "settled" ? money(Number(b.actual_profit_eur), true) : "–"),
      h("td", resultPill(b)),
      h("td", { class: "r" }, b.status === "pending" ? btn("Vyhodnotiť", { icon: "check", cls: "sm primary", onClick: (e) => { e.stopPropagation(); openSettle(b); } }) : null)));

    const historyCard = h("section", { class: "card card-pad bt-history" },
      h("div", { class: "bt-card-head bt-history-head" },
        h("div", null, h("h3", "História stávok"), h("div", { class: "sub" }, `Počet záznamov: ${fmt.num(shown.length)}`)),
        h("div", { class: "bt-history-tools" },
          h("label", { class: "bt-search" }, ico("search", { size: 16 }), h("input", { class: "input", type: "search", placeholder: "Hľadať stávku, tím, stávkovku…", value: query, oninput: (e) => onQuery(e.target.value), "aria-label": "Hľadať v histórii" })))),
      h("div", { class: "bt-filters", role: "tablist", "aria-label": "Filter histórie" },
        ...FILTERS.map(([value, label]) => btn(label, { cls: `sm chip ${filter === value ? "on" : ""}`, onClick: () => { filter = value; paint(); } }))),
      !hasBets
        ? emptyState("Zatiaľ žiadne záznamy", "Pri aktuálnej arbitráži vyberte „Pridať do BetTrackera“. Stávku tým nepodáte.", "ticket")
        : shown.length === 0
          ? emptyState("Nič tu nie je", "Skús iný filter alebo hľadaný výraz.", "search")
          : h("div", { class: "bt-table-wrap" }, h("table", { class: "tbl bt-table" },
              h("thead", h("tr", h("th", "Stávka"), h("th", "Začiatok"), h("th", "Výbery"), h("th", { class: "r" }, "Vklad"), h("th", { class: "r" }, "Zisk"), h("th", "Stav"), h("th", { class: "r" }, "Akcia"))),
              h("tbody", ...betRows))));

    if (ctx.personal) {
      const stats = [profitChart, byBookCard, bySportCard, weekCard, monthCard, calCard];
      render(root, h("div", { class: "bt-page" },
        h("div", { class: "bar bt-personal" },
          h("div", { class: "segments" },
            [["tracker", "Stávky"], ["statistiky", "Štatistiky"], ["zostatky", "Zostatky"]].map(([key, title]) =>
              h("a", { href: `${(typeof location !== "undefined" && location?.pathname) || "static/preview.html"}#${key}`, "aria-current": ctx.personal === key ? "page" : null }, title))),
          h("span", { class: "muted" }, "Lokálna evidencia · bez podávania stávok")),
        h("div", { class: "bt-grid" }, cards,
          ctx.personal === "zostatky" ? balancesCard : ctx.personal === "statistiky"
            ? (sum.settledCount ? stats : [profitChart, calCard]) : historyCard)));
      return;
    }

    render(root, h("div", { class: "page bt-page" },
      h("div", { class: "bt-head" },
        h("div", null, h("h2", "BetTracker"), h("p", { class: "muted" }, "Evidencia prijatých stávok, zostatky a zisk. ")),
        (() => { const demoCount = bets.filter(isDemo).length; return demoCount ? h("span", { class: "pill warn bt-demo-banner" }, ico("info", { size: 13 }), `Ukážkové dáta · ${demoCount} záznamov`) : null; })()),
      h("div", { class: "banner info bt-info" }, ico("info", { size: 16 }), h("span", "BetTracker nikdy nevkladá stávky u stávkovky. Eviduje len záznamy, rezervácie a ručné zostatky – vyhodnotenie je vždy ručné.")),
      h("div", { class: "bt-grid" }, cards, profitChart, byBookCard, bySportCard, weekCard, monthCard, calCard, balancesCard),
      historyCard));
  }

  render(root, h("div", { class: "page bt-page" }, skeleton(6)));
  load();
  return {
    unmount() { mounted = false; },
  };
}
