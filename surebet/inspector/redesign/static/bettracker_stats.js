// Čisté štatistiky BetTrackera (bez DOM) – agregácie nad záznamami stávok.
const DAY = 86400000;
export const round2 = (v) => Math.round((Number(v) || 0) * 100) / 100;

export function startTs(bet) {
  const start = bet?.opportunity?.start;
  return Number(start) || (typeof start === "string" && start.includes("T") && Date.parse(start) / 1000)
    || Number(bet?.legs?.[0]?.start_at) || Number(bet?.created_at) || 0;
}

export const settledBets = (bets) => (bets || []).filter((b) => b.status === "settled" && b.result !== "cancelled");

export function summary(bets, nowSec = Date.now() / 1000) {
  const all = bets || [];
  const settled = settledBets(all);
  let turnover = 0, profit = 0;
  for (const b of settled) {
    turnover += Number(b.total_stake_eur) || 0;
    profit += Number(b.actual_profit_eur) || 0;
  }
  const since30 = nowSec - 30 * DAY / 1000;
  const since7 = nowSec - 7 * DAY / 1000;
  const profitSince = (since) => round2(settled.filter((b) => startTs(b) >= since).reduce((s, b) => s + (Number(b.actual_profit_eur) || 0), 0));
  const pending = all.filter((b) => b.status === "pending");
  return {
    totalProfit: round2(profit),
    turnover: round2(turnover),
    roi: turnover > 0 ? (profit / turnover) * 100 : null,
    profit30: profitSince(since30),
    profit7: profitSince(since7),
    pendingCount: pending.length,
    pendingStake: round2(pending.reduce((s, b) => s + (Number(b.total_stake_eur) || 0), 0)),
    settledCount: settled.length,
  };
}

export function balanceTotal(balances) {
  if (!balances) return { balance: 0, reserved: 0, available: 0 };
  let balance = 0, reserved = 0, available = 0;
  for (const v of Object.values(balances)) {
    balance += Number(v.balance_eur) || 0;
    reserved += Number(v.reserved_eur) || 0;
    available += Number(v.available_eur) || 0;
  }
  return { balance: round2(balance), reserved: round2(reserved), available: round2(available) };
}

export function dailyProfit(bets) {
  const map = new Map();
  for (const b of settledBets(bets)) {
    const d = new Date(startTs(b) * 1000);
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    map.set(key, round2((map.get(key) || 0) + (Number(b.actual_profit_eur) || 0)));
  }
  return map;
}

export function cumulativeSeries(bets) {
  const rows = settledBets(bets)
    .map((b) => [startTs(b) * 1000, Number(b.actual_profit_eur) || 0])
    .filter(([x]) => x > 0)
    .sort((a, b) => a[0] - b[0]);
  const points = [];
  let cum = 0;
  for (const [x, p] of rows) { cum = round2(cum + p); points.push([x, cum]); }
  return points;
}

export function byBook(bets) {
  const map = new Map();
  for (const b of settledBets(bets)) {
    const booked = new Map();
    for (const leg of b.legs || []) {
      const book = leg.book || "?";
      const stake = Number(leg.stake_eur) || 0;
      const actual = leg.actual_payout_eur == null ? (leg.result === "won" ? Number(leg.payout_eur) || 0 : leg.result === "void" ? stake : 0) : Number(leg.actual_payout_eur) || 0;
      booked.set(book, round2((booked.get(book) || 0) + actual - stake));
    }
    for (const [book, profit] of booked) {
      const row = map.get(book) || { book, profit: 0, turnover: 0, count: 0 };
      row.profit = round2(row.profit + profit);
      row.count += 1;
      map.set(book, row);
    }
    for (const leg of b.legs || []) {
      const row = map.get(leg.book || "?");
      if (row) row.turnover = round2(row.turnover + (Number(leg.stake_eur) || 0));
    }
  }
  return [...map.values()].sort((a, b) => b.profit - a.profit)
    .map((r) => ({ ...r, roi: r.turnover > 0 ? (r.profit / r.turnover) * 100 : null }));
}

export function bySport(bets) {
  const map = new Map();
  for (const b of settledBets(bets)) {
    const sport = b.opportunity?.sport || "other";
    const row = map.get(sport) || { sport, market: b.opportunity?.market || "", profit: 0, turnover: 0, count: 0 };
    row.profit = round2(row.profit + (Number(b.actual_profit_eur) || 0));
    row.turnover = round2(row.turnover + (Number(b.total_stake_eur) || 0));
    row.count += 1;
    map.set(sport, row);
  }
  return [...map.values()].sort((a, b) => b.profit - a.profit)
    .map((r) => ({ ...r, roi: r.turnover > 0 ? (r.profit / r.turnover) * 100 : null }));
}

export function weekSeries(bets, weekOffset = 0, nowSec = Date.now() / 1000) {
  const daily = dailyProfit(bets);
  const now = new Date(nowSec * 1000);
  const dow = (now.getDay() + 6) % 7; // pondelok = 0
  const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - dow + weekOffset * 7);
  const bars = [];
  for (let i = 0; i < 7; i++) {
    const d = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + i);
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    bars.push({ label: ["Po", "Ut", "St", "Št", "Pi", "So", "Ne"][i], value: daily.get(key) || 0, date: key });
  }
  return { bars, monday };
}

export function monthSeries(bets, nowSec = Date.now() / 1000) {
  const map = new Map();
  for (const b of settledBets(bets)) {
    const d = new Date(startTs(b) * 1000);
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    map.set(key, round2((map.get(key) || 0) + (Number(b.actual_profit_eur) || 0)));
  }
  const keys = [...map.keys()].sort();
  const now = new Date(nowSec * 1000);
  const cur = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
  if (!map.has(cur)) map.set(cur, 0);
  const all = [...map.keys()].sort();
  const months = ["jan", "feb", "mar", "apr", "máj", "jún", "júl", "aug", "sep", "okt", "nov", "dec"];
  return all.map((k) => {
    const [y, m] = k.split("-").map(Number);
    return { label: `${months[m - 1]} ${y}`, value: map.get(k) || 0, key: k };
  });
}

export function calendarMonth(bets, year, month) {
  const daily = dailyProfit(bets);
  const first = new Date(year, month, 1);
  const startDow = (first.getDay() + 6) % 7;
  const daysInMonth = new Date(year, month + 1, 0).getDate();
  const cells = [];
  for (let i = 0; i < startDow; i++) cells.push(null);
  for (let d = 1; d <= daysInMonth; d++) {
    const key = `${year}-${String(month + 1).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
    cells.push({ day: d, key, profit: daily.has(key) ? daily.get(key) : null });
  }
  return { cells, total: round2([...daily.entries()].filter(([k]) => k.startsWith(`${year}-${String(month + 1).padStart(2, "0")}-`)).reduce((s, [, v]) => s + v, 0)) };
}

export function filterBets(bets, { filter = "all", query = "" } = {}) {
  const q = query.trim().toLowerCase();
  return (bets || []).filter((b) => {
    if (filter === "pending" && b.status !== "pending") return false;
    if (filter === "settled" && b.status !== "settled") return false;
    if (filter === "won" && b.result !== "won") return false;
    if (filter === "lost" && b.result !== "lost") return false;
    if (filter === "void" && b.result !== "void") return false;
    if (!q) return true;
    const hay = [
      b.opportunity?.home, b.opportunity?.away, b.opportunity?.league, b.opportunity?.market,
      b.id, ...(b.legs || []).flatMap((l) => [l.book, l.bookmaker, l.event_name, l.selection_name, l.market_name]),
    ].filter(Boolean).join(" ").toLowerCase();
    return hay.includes(q);
  });
}

export function settleProjection(bet, results) {
  const perBook = new Map();
  let totalActual = 0;
  (bet?.legs || []).forEach((leg, i) => {
    const result = results[i];
    const stake = Number(leg.stake_eur) || 0;
    const payout = result === "won" ? Number(leg.payout_eur) || 0 : result === "void" ? stake : 0;
    totalActual += payout;
    const row = perBook.get(leg.book) || { book: leg.book, delta: 0, released: 0 };
    row.delta = round2(row.delta + payout - stake);
    row.released = round2(row.released + stake);
    perBook.set(leg.book, row);
  });
  const profit = round2(totalActual - (Number(bet?.total_stake_eur) || 0));
  const result = results.length && results.every((r) => r === "void") ? "void"
    : profit > 0 ? "won" : profit < 0 ? "lost" : "even";
  return { perBook: [...perBook.values()], profit, result, totalActual: round2(totalActual) };
}
