// Testy zberača DOXXbetu bez siete a bez Chrome.
import assert from 'node:assert/strict';
import {DoxxCollector, trimDoxx, listReq, detailReq, fetchExpression, DOXX_ORIGIN} from './doxx.mjs';

function world(handler, extra = {}) {
  const w = {t: 1e6, sent: [], calls: [], saved: null, busy: 0, maxBusy: 0, plan: {at: 1e6, wanted: {doxxbet: []}, hot: {doxxbet: []}}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); }, plan: () => w.plan, say: () => {},
    cfg: {...extra.cfg}, load: () => extra.state || {}, save: o => { w.saved = o; },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
      w.busy++; w.maxBusy = Math.max(w.maxBusy, w.busy);
      w.calls.push({path, body, t: w.t});
      await Promise.resolve();
      const r = await handler(path, body, w);
      w.busy--;
      return JSON.stringify(typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)});
    }};
  return w;
}
const list = {junk: 1, EventChanceTypes: {a: {EventID: 1, EventName: 'A - B', BetradarSportID: 1, EventChanceTypeID: 11, ChanceTypeName: 'Výsledok', x: 1},
  b: {EventID: 1, BetradarSportID: 1, EventChanceTypeID: 12, ChanceTypeName: 'Počet gólov'}, c: {EventID: 2, BetradarSportID: 99, EventChanceTypeID: 13, ChanceTypeName: 'Výsledok'}},
  Odds: {x: {EventChanceTypeID: 11, TipType: '1', OddsRate: 2.1, Status: 1, z: 1}, y: {EventChanceTypeID: 12, TipType: 'o', OddsRate: 1.9}}};
const det = id => ({Event: {EventID: id, n: 1}, EventChanceTypes: [{EventID: id, EventChanceTypeID: 21, ChanceTypeID: 'uf:18', ChanceTypeName: 'Počet gólov'},
  {EventID: id, EventChanceTypeID: 22, ChanceTypeID: 'uf:999', ChanceTypeName: 'Presný výsledok'}], Odds: [{EventChanceTypeID: 21, TipType: 'o', OddsRate: 1.9}, {EventChanceTypeID: 22, OddsRate: 9}]});
const handler = (path, body) => path === '/offer/GetOfferList' ? list : path === '/offer/GetOfferEventDetail' ? det(body.eventId) : 404;

let t = trimDoxx(list);
assert.deepEqual(t.EventChanceTypes.map(c => c.EventChanceTypeID), [11]); assert.deepEqual(t.Odds, [{EventChanceTypeID: 11, TipType: '1', OddsRate: 2.1, Status: 1}]);
t = trimDoxx(det(5));
{ const d2 = trimDoxx({Event: {EventID: 1}, EventChanceTypes: ['uf:11', 'uf:60', 'uf:19', 'uf:20', 'uf:64', 'uf:69'].map((c, i) => ({EventChanceTypeID: i, ChanceTypeID: c, ChanceTypeName: 'x'})), Odds: [0, 1, 2, 3, 4, 5].map(i => ({EventChanceTypeID: i, TipType: '1', OddsRate: 2, Status: 'active'}))});
  assert.deepEqual(d2.EventChanceTypes.map(c => c.ChanceTypeID), ['uf:11', 'uf:60', 'uf:19', 'uf:20']); assert.equal(d2.Odds.length, 4); }   // 11. 11. 2026: bez remízy, 1. polčas, góly tímu
assert.deepEqual(t.Event, {EventID: 5}); assert.equal(t.EventChanceTypes.length, 1); assert.equal(t.Odds.length, 1);
assert.ok(fetchExpression(listReq('TD')).includes('doxxbet\\.sk') && fetchExpression(listReq('TD')).includes("method: 'POST'"));

let w = world(handler);
w.plan.wanted.doxxbet = ['101', '102'];
let c = new DoxxCollector(w.d);
assert.equal(c.site, 'doxxbet'); assert.equal(c.rate, 1.2); assert.equal(c.K, 1); assert.equal(c.roundSec, 15);
await c.round();
assert.deepEqual(w.calls.map(x => x.body.date || x.body.eventId), ['TD', 'TM', 101, 102], 'dnes, zajtra, potom hľadané; ďaleký zoznam pri 32 h nie');
assert.equal(w.maxBusy, 1);
for (let i = 1; i < w.calls.length; i++) assert.ok(w.calls[i].t - w.calls[i - 1].t >= 0.9, 'najviac 1,2 požiadavky/s');
assert.ok(w.sent.every(x => x.url.startsWith(DOXX_ORIGIN + '/offer/GetOffer') && x.captured_at > 0));
assert.deepEqual(w.sent[0].body, {sportEvent: -1, sport: -1, region: -1, leaugeCup: -1, live: 0, date: 'TD', top: 0}, 'telo požiadavky ide na server (rozlíši súbory)');
assert.deepEqual(w.sent[2].body, {eventId: 101}); assert.equal(w.sent[2].data.EventChanceTypes.length, 1);
assert.equal(c.stat.events, 2);

// ďalšie kolo hneď nič; po 15 s len zoznamy, po 45 s aj hľadané
let n = w.calls.length; await c.round(); assert.equal(w.calls.length, n);
w.t += 16; await c.round(); assert.equal(w.calls.length, n + 2);
w.t += 31; await c.round(); assert.equal(w.calls.length, n + 6);

// horúce každých 10 s
w.plan = {at: w.t, wanted: {doxxbet: []}, hot: {doxxbet: ['101']}};
n = w.calls.length; w.t += 16; await c.round(); assert.ok(w.calls.slice(n).some(x => x.body.eventId === 101), 'horúci po 15 s');
n = w.calls.length; w.t += 5; await c.round(); assert.ok(!w.calls.slice(n).some(x => x.body.eventId === 101), 'po 5 s ešte nie');

// horizont nad 48 h: aj zoznam po zajtrajšku (raz za 5 min)
w = world(handler, {cfg: {doxx_hours: 72}}); c = new DoxxCollector(w.d);
await c.round(); assert.equal(w.calls.length, 3); assert.ok(w.calls.some(x => /^\d{4}-\d\d-\d\d$/.test(String(x.body.date))));
w.t += 16; await c.round(); assert.equal(w.calls.length, 5);

// strop sa nedá zvýšiť; po 403 30 min stop a 0,9/s, najmenej 0,5/s
assert.equal(new DoxxCollector(world(handler, {cfg: {doxx_rps: 5}}).d).rate, 1.5);
w = world(() => 403); c = new DoxxCollector(w.d);
await c.round();
assert.ok(c.blocked()); assert.ok(Math.abs(c.cap - 0.9) < 1e-9); assert.equal(w.calls.length, 1);
assert.ok(w.sent.some(x => x.url === DOXX_ORIGIN + '/__surebet_blocked' && x.data.status === 403));
assert.equal(new DoxxCollector(world(handler, {state: {cap: 0.1}}).d).rate, 0.5);

// SIMULÁCIA 40 minút: 5 horúcich + 200 hľadaných, odpoveď trvá 0,35 s (zoznam 1,2 s). Meria sa, ako často sa čo obnoví.
{
  const sim = world(async (path, body, ww) => { ww.t += path === '/offer/GetOfferList' ? 1.2 : 0.35; return path === '/offer/GetOfferList' ? list : det(body.eventId); });
  const ids = Array.from({length: 200}, (_, i) => String(1000 + i)), hot = ids.slice(0, 5);
  const col = new DoxxCollector(sim.d);
  const t0 = sim.t;
  sim.plan = {at: sim.t, wanted: {doxxbet: ids}, hot: {doxxbet: hot}};
  const origNow = sim.d.now; sim.d.plan = () => ({...sim.plan, at: origNow()});
  await col.run(() => sim.t - t0 >= 2400);
  const span = sim.t - t0, times = {};
  for (const x of sim.calls) { const k = x.body.date || String(x.body.eventId); (times[k] = times[k] || []).push(x.t); }
  const avg = k => times[k] && times[k].length > 1 ? (times[k].at(-1) - times[k][0]) / (times[k].length - 1) : Infinity;
  const mean = a => a.reduce((x, y) => x + y, 0) / a.length, worst = a => Math.max(...a);
  const r = {rate: sim.calls.length / span, lists: avg('TD'), hot: mean(hot.map(avg)), hotWorst: worst(hot.map(avg)), top15: mean(ids.slice(5, 15).map(avg)),
    mid: mean(ids.slice(15, 60).map(avg)), restAvg: mean(ids.slice(60).map(avg).filter(Number.isFinite)), rest: ids.slice(60).filter(k => times[k]).length, maxBusy: sim.maxBusy};
  console.log('simulácia 40 min:', JSON.stringify(Object.fromEntries(Object.entries(r).map(([k, v]) => [k, +v.toFixed(2)]))));
  assert.ok(r.rate <= 1.2, 'tempo ≤ 1,2/s'); assert.equal(r.maxBusy, 1);
  for (let i = 1; i < sim.calls.length; i++) assert.ok(sim.calls[i].t - sim.calls[i - 1].t >= 0.9);
  assert.ok(r.lists <= 22, 'zoznamy do ~20 s: ' + r.lists);
  assert.ok(r.hotWorst <= 20, 'horúce do 20 s: ' + r.hotWorst);
  assert.ok(r.top15 <= 75, 'prvých 15 do ~1 min: ' + r.top15);
  assert.ok(r.rest >= 140, 'aj ostatné sa obnovujú: ' + r.rest);
  assert.ok(r.restAvg <= 570, 'ostatné pod 10 min (server staršie nepoužije): ' + r.restAvg);
}
// Strop horúcich: plán pošle 60 horúcich (cdp_source.plan = prvých 60 podľa štartu), ale pri 1,2/s
// sa za 15 s stihne len štvrť stropu (hotLimit = 5). Bez stropu si horúce vezmú celý rad a ostatné
// zápasy prepadnú cez MAX_AGE (600 s) – simulácia 467 zápasov: 25 % čerstvých, p90 medzera 2109 s;
// so stropom 78 % a p90 825 s (60 min, rovnaký plán aj tempo).
{
  const sim = world(async (path, body, ww) => { ww.t += path === '/offer/GetOfferList' ? 1.2 : 0.35; return path === '/offer/GetOfferList' ? list : det(body.eventId); });
  const ids = Array.from({length: 467}, (_, i) => String(1000 + i)), hot = ids.slice(0, 60);
  const col = new DoxxCollector(sim.d);
  const t0 = sim.t;
  sim.plan = {at: sim.t, wanted: {doxxbet: ids}, hot: {doxxbet: hot}};
  const origNow = sim.d.now; sim.d.plan = () => ({...sim.plan, at: origNow()});
  assert.equal(col.hotLimit, 5, 'štvrtina stropu 1,2/s na 15 s = 5 zápasov');
  await col.run(() => sim.t - t0 >= 3600);
  const times = {};
  for (const x of sim.calls) if (x.body.eventId) (times[x.body.eventId] = times[x.body.eventId] || []).push(x.t);
  const avg = k => times[k] && times[k].length > 1 ? (times[k].at(-1) - times[k][0]) / (times[k].length - 1) : Infinity;
  const mean = a => a.reduce((x, y) => x + y, 0) / a.length;
  const all = ids.map(avg).sort((a, b) => a - b), q = p => all[Math.min(all.length - 1, Math.floor(all.length * p))];
  const r = {rate: sim.calls.length / (sim.t - t0), hotTop: mean(hot.slice(0, 5).map(avg)), hotBeyond: mean(hot.slice(5, 20).map(avg)),
    seen: ids.filter(k => times[k]).length, med: q(0.5), p90: q(0.9), worst: q(1)};
  console.log('simulácia stropu horúcich 60 min:', JSON.stringify(Object.fromEntries(Object.entries(r).map(([k, v]) => [k, +v.toFixed(1)]))));
  assert.ok(r.rate <= 1.2 && sim.maxBusy === 1, 'tempo a jeden rad ostávajú');
  assert.ok(r.hotTop <= 70, 'prvých 5 horúcich do ~1 min: ' + r.hotTop.toFixed(0));
  assert.ok(r.hotBeyond >= 3 * r.hotTop, 'šiesty a ďalší horúci už bežným tempom: ' + r.hotBeyond.toFixed(0));
  assert.equal(r.seen, ids.length, 'každý hľadaný zápas sa aspoň raz obnovil');
  assert.ok(r.p90 <= 900, 'p90 medzera pod max_age 600 s s rezervou: ' + r.p90.toFixed(0));
}
console.log('doxx: všetky testy prešli ✅');
