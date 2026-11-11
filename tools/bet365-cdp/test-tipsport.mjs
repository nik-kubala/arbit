// Testy zberača Tipsportu bez siete a bez Chrome: atrapa stránky odpovedá na výrazy fetch.
import assert from 'node:assert/strict';
import {TipsportCollector, trimList, trimDetail, listBody, detailPath, fetchExpression, countMatches, LIST_PATH, TIPSPORT_ORIGIN} from './tipsport.mjs';

function world(handler, extra = {}) {
  const w = {t: 1000, sent: [], calls: [], saved: null, busy: 0, maxBusy: 0, plan: {at: 1000, wanted: {tipsport: []}, hot: {tipsport: []}}, verify: {}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); }, plan: () => w.plan, verify: () => w.verify, say: () => {},
    cfg: {...extra.cfg}, load: () => extra.state || {}, save: o => { w.saved = o; },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const b = /body: ("(?:[^"\\]|\\.)*")/.exec(expr);
      const body = b ? JSON.parse(JSON.parse(b[1])) : null;
      w.busy++; w.maxBusy = Math.max(w.maxBusy, w.busy);
      w.calls.push({path, body, t: w.t});
      w.t += 0.12;                                  // požiadavka trvá 0,12 s
      const r = await handler(path, body, w);
      w.busy--;
      return JSON.stringify(typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)});
    }};
  return w;
}
const offer = (id, n) => ({junk: 1, offerSuperSports: [{id, name: 'S', matchesTotalCount: n, x: 1, tabs: [
  {offerCompetitionAnnuals: [{name: 'Liga', oppHeaders: ['1', '10', '0', '02', '2'], y: 1, matches: Array.from({length: n}, (_, i) => ({id: 100 + i, url: '/kurzy/zapas/a-b/' + (100 + i),
    dateClosed: '2026-11-12T18:00:00+01:00', participantHome: 'A', participantVisiting: 'B', nameFull: 'A - B', junk: 2,
    oppRows: [{oppsTab: [{label: 'A', odd: 2.1, bettingEnabled: true, id: 9}, null, {label: 'X', odd: 3.3, bettingEnabled: true}]}, {oppsTab: []}]}))}]},
  {offerCompetitionAnnuals: [{name: 'iná záložka', matches: [{id: 1}]}]}]}]});
const det = id => ({match: {id: Number(id), nameFull: 'A - B', dateClosed: 'x', junk: 1, eventTables: [{name: 'Výsledok zápasu', boxes: []}, {name: 'Presný výsledok'}]}});

// orezanie
let t = trimList(offer(16, 2));
assert.equal(t.offerSuperSports[0].tabs.length, 1); assert.equal(countMatches(t), 2);
const m0 = t.offerSuperSports[0].tabs[0].offerCompetitionAnnuals[0].matches[0];
assert.deepEqual(m0.oppRows, [{oppsTab: [{label: 'A', odd: 2.1, bettingEnabled: true}, null, {label: 'X', odd: 3.3, bettingEnabled: true}]}]);
assert.ok(!('junk' in m0) && !('nameFull' in m0) && !('junk' in t));
assert.deepEqual(trimList({a: 1}), {a: 1});
assert.deepEqual(trimDetail(det(5)).match.eventTables, [{name: 'Výsledok zápasu', boxes: []}]);
assert.deepEqual(trimDetail({match: {id: 1, eventTables: ['Výsledok zápasu bez remízy', 'Výsledok 1. polčasu', 'Počet gólov tímu v zápase', 'Výsledok 2. polčasu', 'Počet rohov v zápase'].map(name => ({name}))}}).match.eventTables.map(t => t.name),
  ['Výsledok zápasu bez remízy', 'Výsledok 1. polčasu', 'Počet gólov tímu v zápase']);      // 11. 11. 2026: ďalšie futbalové trhy
assert.equal(detailPath('123'), '/rest/offer/v3/matches/123?fromResults=false');
assert.equal(listBody(16).id, 16); assert.equal(listBody(16).withLive, false);
assert.ok(fetchExpression('/x').includes('tipsport\\.sk') && !fetchExpression('/x').includes('POST') && fetchExpression('/x', {a: 1}).includes("method: 'POST'"));

const handler = (path, body) => path === LIST_PATH ? offer(body.id, body.id === 16 ? 3 : 1) : /\/v3\/matches\/(\d+)/.test(path) ? det(/matches\/(\d+)/.exec(path)[1]) : 404;

// poradie: najprv zoznamy všetkých športov, potom hľadané zápasy; vždy len jedna požiadavka a najviac 1/s
let w = world(handler);
w.plan.wanted.tipsport = ['201', '202', 'zle', '201'];
let c = new TipsportCollector(w.d);
assert.equal(c.rate, 1);
for (let i = 0; i < 6; i++) assert.equal(await c.step(), true);
assert.deepEqual(w.calls.slice(0, 4).map(x => x.body && x.body.id).sort(), [16, 23, 43, 47]);
assert.deepEqual(w.calls.slice(4).map(x => x.path), [detailPath('201'), detailPath('202')]);
assert.equal(await c.step(), false, 'nič splatné');
assert.equal(w.maxBusy, 1);
for (let i = 1; i < w.calls.length; i++) assert.ok(w.calls[i].t - w.calls[i - 1].t >= 1.12, 'medzera od konca požiadavky ≥ 1 s');
assert.equal(c.events, 6);
const lists = w.sent.filter(x => x.url === TIPSPORT_ORIGIN + LIST_PATH);
assert.equal(lists.length, 4); assert.equal(new Set(lists.map(x => x.body)).size, 4, 'každý šport má vlastné telo = vlastný súbor na serveri');
assert.ok(lists.every(x => x.captured_at > 0 && x.data.offerSuperSports));
assert.ok(w.sent.some(x => x.url === TIPSPORT_ORIGIN + '/rest/offer/v3/matches/201' && x.body === null && x.data.match.eventTables.length === 1));

// overenie tipu má prednosť pred všetkým a to isté overenie sa nerobí dvakrát
w.t += 100; w.verify = {tipsport: [['777', 5000.5]]};
await c.step();
assert.equal(w.calls.at(-1).path, detailPath('777')); assert.equal(c.stat.verifies, 1);
await c.step();
assert.ok(w.calls.at(-1).body, 'potom zoznam, nie znova overenie');
w.verify = {tipsport: [['777', 5009.1]]};         // nová žiadosť o ten istý zápas
await c.step();
assert.equal(w.calls.at(-1).path, detailPath('777'));

// horúce zápasy každých 30 s, len pri čerstvom pláne
w = world(handler, {cfg: {tipsport_list_sec: 1000}}); c = new TipsportCollector(w.d);
for (let i = 0; i < 4; i++) await c.step();
w.plan = {at: w.t, wanted: {tipsport: []}, hot: {tipsport: ['300']}};
await c.step(); assert.equal(w.calls.at(-1).path, detailPath('300'));
assert.equal(await c.step(), false);
w.t += 31; w.plan.at = w.t; await c.step(); assert.equal(w.calls.at(-1).path, detailPath('300'));
w.t += 31; w.plan.at = w.t - 100; await c.step(); assert.equal(await c.step(), false, 'starý plán: horúce nie');

// 429: 30 min stop, tempo ×0,75, hlásenie na server, stav uložený; po reštarte platí ďalej
w = world(() => 429); c = new TipsportCollector(w.d);
await c.step();
assert.ok(c.blocked()); assert.equal(c.cap, 0.75); assert.deepEqual(w.saved, {cap: 0.75, blockedUntil: c.blockedUntil});
assert.ok(w.sent.some(x => x.url.endsWith('/__surebet_blocked') && x.data.status === 429));
const n = w.calls.length; await c.step(); await c.step(); assert.equal(w.calls.length, n, 'počas bloku žiadna požiadavka');
const w2 = world(handler, {state: w.saved}); const c2 = new TipsportCollector(w2.d);
assert.ok(c2.blocked()); assert.equal(c2.rate, 0.75);

// strop tempa sa nedá zvýšiť nad 1/s ani nastavením
assert.equal(new TipsportCollector(world(handler, {cfg: {tipsport_rps: 10}}).d).rate, 1);
assert.equal(new TipsportCollector(world(handler, {cfg: {tipsport_rps: 0.5}}).d).rate, 0.5);

// slučka: stav pre panel, koniec pri zatvorenej karte / zlej stránke
w = world(handler); c = new TipsportCollector(w.d);
let k = 0; assert.equal(await c.run(() => ++k > 12), 'stopped');
assert.ok(w.sent.some(x => x.url.endsWith('/__surebet_state') && x.data.site === 'tipsport' && x.data.tab === 'automat'));
w = world(handler); w.d.evalAsync = async () => JSON.stringify({s: -2, h: 'x'}); c = new TipsportCollector(w.d);
assert.equal(await c.run(() => false), 'page');

// SIMULÁCIA 40 minút: 10 horúcich + 180 hľadaných, odpoveď 0,12 s.
{
  const sim = world(handler); const col = new TipsportCollector(sim.d);
  const ids = Array.from({length: 180}, (_, i) => String(5000 + i)), hot = ids.slice(0, 10), t0 = sim.t;
  sim.d.plan = () => ({at: sim.t, wanted: {tipsport: ids}, hot: {tipsport: hot}});
  await col.run(() => sim.t - t0 >= 2400);
  const times = {};
  for (const x of sim.calls) { const k = x.body ? 'L' + x.body.id : x.path.split('/').pop().split('?')[0]; (times[k] = times[k] || []).push(x.t); }
  const avg = k => times[k] && times[k].length > 1 ? (times[k].at(-1) - times[k][0]) / (times[k].length - 1) : Infinity;
  const mean = a => a.reduce((x, y) => x + y, 0) / a.length;
  const r = {rate: sim.calls.length / (sim.t - t0), list: avg('L16'), hot: mean(hot.map(avg)), top15: mean(ids.slice(10, 15).map(avg)), mid: mean(ids.slice(15, 60).map(avg)),
    restSeen: ids.slice(60).filter(k => times[k]).length, maxBusy: sim.maxBusy};
  console.log('simulácia 40 min:', JSON.stringify(Object.fromEntries(Object.entries(r).map(([k, v]) => [k, +v.toFixed(2)]))));
  assert.ok(r.rate <= 1); assert.equal(r.maxBusy, 1);
  assert.ok(r.list <= 36 && r.hot <= 40 && r.top15 <= 80 && r.mid <= 420, JSON.stringify(r));
}
console.log('tipsport: všetky testy prešli');
