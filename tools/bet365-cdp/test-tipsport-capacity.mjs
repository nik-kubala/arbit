// Offline: node test-tipsport-capacity.mjs load.json [pôvodný/tipsport-plan.mjs]
// /api/tree → {TipsportSK: [[sekundy do štartu, počet trhov, anonymná súťaž], ...]}.
// Statická záťaž: rovnaké horizonty, bez odchodu starých cien z menovateľa.
// Model: 1 trh na zápas z discovery, zvyšok z detailu, 2 otvorené výbery/trh.
// Nejde o rekonštrukciu jednotlivých odpovedí, distribúcie klasifikácie ani SLA.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {resolve} from 'node:path';
import * as current from './tipsport-plan.mjs';

const input = process.argv[2] ? JSON.parse(readFileSync(process.argv[2])).TipsportSK :
  Array.from({length: 300}, (_, i) => [120 + i * 40, i < 80 ? 2 : 1 + i % 45]);
const load = input.filter(([lead, n]) => lead > 0 && n > 0);
const ttl = 300, rate = 0.45, base = 1e6; // pozorované detaily/s, nie celý HTTP rozpočet
function replay({MatchBook, ViewBook, planNext, pickDetail}) {
  const matches = new MatchBook(), views = new ViewBook(), history = [];
  const sample = () => ({ages: new Map(), expired: 0, total: 0});
  const all = sample(), near = sample();
  let disc = base, calls = 0;
  const add = (s, age, cells) => {
    const k = Math.round(age);
    s.ages.set(k, (s.ages.get(k) || 0) + cells);
    s.total += cells;
    if (age >= ttl) s.expired += cells;
  };
  load.forEach(([lead, n], i) => matches.observe(i, {start: base + lead, countTables: n,
    detailCells: 2 * n, detailAt: base - (i * 137 % 2100)}, base));
  // Pohľady a verify mimo simulácie, planner sám odpočíta discovery.
  const budgetRps = rate + 1 / 60;
  for (let step = 1; step <= Math.floor(1800 * rate); step++) {
    const now = base + step / rate, rows = {}, native_due = {};
    if (now - disc >= 60) disc = now;
    for (const m of matches.all()) {
      m.start = now + load[m.id][0];
      const age = now - m.detailAt, n = m.countTables - 1;
      // Model vyššie: prvý trh vráti aj každé discovery.
      m.remainingDetail = {size: disc > m.detailAt ? 2 * n : m.detailCells};
      const due = n && age >= ttl - 120 ? 1 : 0;
      rows[m.id] = [1 + (n > 0), due, 0, (n ? m.detailAt : disc) + ttl, due];
      if (n && age >= ttl) native_due[m.id] = [m.detailAt, 2 * n];
      if (step % 15 === 0 && now >= base + 900) {
        add(all, now - disc, 2);
        if (n) add(all, age, 2 * n);
        if (load[m.id][0] < 3600) {
          add(near, now - disc, 2);
          if (n) add(near, age, 2 * n);
        }
      }
    }
    const plan = {at: now, scheduling: {tipsport: {rows, native_due}}};
    const w = planNext({now, matches, views, budgetRps, plan, discovery: {complete: true, finishedAt: disc}});
    const job = pickDetail(w.detailJobs, history, w.shares);
    if (!job) continue;
    history.push(job);
    if (history.length > 20) history.shift();
    matches.get(job.id).detailAt = now;
    calls++;
  }
  function report({ages, total, expired}) {
    if (!total) return null;
    const bins = [...ages].sort(([a], [b]) => a - b);
    function quantile(p) {
      let left = total * p;
      for (const [age, count] of bins) if ((left -= count) <= 0) return age;
    }
    return {total, p50: quantile(.5), p95: quantile(.95), expiredPct: +(100 * expired / total).toFixed(2)};
  }
  assert.ok(calls && all.total && calls <= 1800 * rate);
  return {fixtures: load.length, calls, ...report(all), near: report(near)};
}
const after = replay(current);
console.log({after});
if (process.argv[3]) {
  const before = replay(await import(resolve(process.argv[3])));
  console.log({before});
  assert.equal(after.total, before.total);
  assert.ok(after.calls <= before.calls && after.expiredPct < before.expiredPct && after.p50 < before.p50 && after.p95 < before.p95);
}
