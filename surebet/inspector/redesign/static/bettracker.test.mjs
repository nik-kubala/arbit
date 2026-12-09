// node surebet/inspector/redesign/static/bettracker.test.mjs
import assert from "node:assert/strict";
import {
  summary, balanceTotal, cumulativeSeries, byBook, bySport,
  weekSeries, monthSeries, calendarMonth, filterBets, settleProjection,
} from "./bettracker_stats.js";

const NOW = 1_700_000_000; // 14. 11. 2023 22:13 UTC
const leg = (book, stake, price, result) => ({
  book, bookmaker: book, stake_eur: stake, price,
  payout_eur: Math.round(stake * price * 100) / 100,
  result,
  actual_payout_eur: result === "won" ? Math.round(stake * price * 100) / 100 : result === "void" ? stake : 0,
  selection_name: "X", market_name: "M", event_name: "A – B",
});
const bet = (start, profit, legs, extra = {}) => ({
  id: extra.id || "bt_x", status: extra.status || "settled", result: extra.result || (profit > 0 ? "won" : profit < 0 ? "lost" : "even"),
  actual_profit_eur: profit, total_stake_eur: legs.reduce((s, l) => s + l.stake_eur, 0),
  legs, created_at: start - 3600,
  opportunity: { start, sport: extra.sport || "football", home: "A", away: "B", league: "Liga", market: "M" },
  source: extra.source,
});

// 1) súhrn: ROI = zisk / obrat vyhodnotených; pending sa nezapočítava
{
  const bets = [
    bet(NOW - 86400, 10, [leg("fortuna", 20, 2.1, "won"), leg("tipsport", 21, 2, "lost")]),
    bet(NOW - 40 * 86400, -5, [leg("fortuna", 10, 2, "lost"), leg("nike", 10, 2, "void")], { id: "bt_old" }),
    bet(NOW - 86400, 0, [leg("stake", 5, 2, null)], { status: "pending", result: null, id: "bt_p" }),
    { ...bet(NOW - 86400, 99, [leg("stake", 5, 2, "won")], { id: "bt_c" }), status: "cancelled" },
  ];
  const s = summary(bets, NOW);
  assert.equal(s.totalProfit, 5);
  assert.equal(s.turnover, 61);
  assert.ok(Math.abs(s.roi - (5 / 61) * 100) < 1e-9);
  assert.equal(s.profit30, 10);
  assert.equal(s.profit7, 10);
  assert.equal(s.pendingCount, 1);
  assert.equal(s.pendingStake, 5);
  assert.equal(balanceTotal({ fortuna: { balance_eur: 100, reserved_eur: 20, available_eur: 80 } }).available, 80);
}

// 2) kumulatívny vývoj podľa začiatku zápasu
{
  const bets = [
    bet(2000, 5, [leg("fortuna", 10, 2, "won"), leg("nike", 10, 2, "lost")], { id: "a" }),
    bet(1000, 3, [leg("fortuna", 10, 2, "won"), leg("nike", 10, 2, "lost")], { id: "b" }),
  ];
  assert.deepEqual(cumulativeSeries(bets), [[1000000, 3], [2000000, 8]]);
}

// 3) podľa stávkovky: profit nohy = výplata − vklad; void = 0
{
  const bets = [bet(NOW, 1, [leg("fortuna", 20, 2.1, "won"), leg("tipsport", 21, 2, "lost")])];
  const rows = byBook(bets);
  assert.equal(rows.find((r) => r.book === "fortuna").profit, 22);
  assert.equal(rows.find((r) => r.book === "tipsport").profit, -21);
  const srows = bySport(bets);
  assert.equal(srows[0].sport, "football");
  assert.equal(srows[0].profit, 1);
}

// 4) týždeň, mesiace, kalendár
{
  const bets = [bet(NOW, 7, [leg("fortuna", 10, 2, "won"), leg("nike", 10, 2, "lost")])];
  const wk = weekSeries(bets, 0, NOW);
  assert.equal(wk.bars.length, 7);
  assert.ok(wk.bars.some((b) => b.value === 7));
  assert.equal(monthSeries(bets, NOW).at(-1).value, 7);
  const cal = calendarMonth(bets, 2023, 10);
  assert.ok(cal.cells.some((c) => c && c.profit === 7));
  assert.equal(cal.total, 7);
}

// 5) filtre a vyhľadávanie
{
  const bets = [
    bet(NOW, 5, [leg("fortuna", 10, 2, "won")], { id: "bt_1" }),
    bet(NOW, -5, [leg("nike", 10, 2, "lost")], { id: "bt_2", result: "lost" }),
    bet(NOW, 0, [leg("stake", 10, 2, null)], { status: "pending", result: null, id: "bt_3" }),
  ];
  assert.equal(filterBets(bets, { filter: "all" }).length, 3);
  assert.equal(filterBets(bets, { filter: "pending" }).length, 1);
  assert.equal(filterBets(bets, { filter: "won" }).length, 1);
  assert.equal(filterBets(bets, { filter: "all", query: "bt_2" }).length, 1);
  assert.equal(filterBets(bets, { filter: "all", query: "fortuna" }).length, 1);
}

// 6) projekcia vyhodnotenia nikdy nepredvyplní výsledok – počíta z výberu
{
  const b = bet(NOW, 0, [leg("fortuna", 20, 2.1, null), leg("tipsport", 21, 2, null)], { status: "pending", result: null });
  b.legs.forEach((l) => { l.result = null; l.actual_payout_eur = null; });
  const p = settleProjection(b, ["won", "lost"]);
  assert.equal(p.profit, 1);
  assert.equal(p.result, "won");
  assert.equal(p.perBook.find((r) => r.book === "fortuna").delta, 22);
  const v = settleProjection(b, ["void", "void"]);
  assert.equal(v.result, "void");
  assert.equal(v.profit, 0);
}

console.log("bettracker stats: OK");
