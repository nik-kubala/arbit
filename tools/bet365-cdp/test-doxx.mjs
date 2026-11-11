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
assert.deepEqual(t.Event, {EventID: 5}); assert.equal(t.EventChanceTypes.length, 1); assert.equal(t.Odds.length, 1);
assert.ok(fetchExpression(listReq('TD')).includes('doxxbet\\.sk') && fetchExpression(listReq('TD')).includes("method: 'POST'"));

let w = world(handler);
w.plan.wanted.doxxbet = ['101', '102'];
let c = new DoxxCollector(w.d);
assert.equal(c.site, 'doxxbet'); assert.equal(c.rate, 1.2); assert.equal(c.K, 1); assert.equal(c.roundSec, 30);
await c.round();
assert.deepEqual(w.calls.map(x => x.body.date || x.body.eventId), ['TD', 'TM', 101, 102], 'dnes, zajtra, potom hľadané; ďaleký zoznam pri 32 h nie');
assert.equal(w.maxBusy, 1);
for (let i = 1; i < w.calls.length; i++) assert.ok(w.calls[i].t - w.calls[i - 1].t >= 0.9, 'najviac 1,2 požiadavky/s');
assert.ok(w.sent.every(x => x.url.startsWith(DOXX_ORIGIN + '/offer/GetOffer') && x.captured_at > 0));
assert.deepEqual(w.sent[0].body, {sportEvent: -1, sport: -1, region: -1, leaugeCup: -1, live: 0, date: 'TD', top: 0}, 'telo požiadavky ide na server (rozlíši súbory)');
assert.deepEqual(w.sent[2].body, {eventId: 101}); assert.equal(w.sent[2].data.EventChanceTypes.length, 1);
assert.equal(c.stat.events, 2);

// ďalšie kolo hneď nič; po 30 s zoznamy aj hľadané
let n = w.calls.length; await c.round(); assert.equal(w.calls.length, n);
w.t += 31; await c.round(); assert.equal(w.calls.length, n + 4);

// horúce každých 10 s
w.plan = {at: w.t, wanted: {doxxbet: []}, hot: {doxxbet: ['101']}};
n = w.calls.length; w.t += 11; await c.hotOnce(); assert.equal(w.calls.length, n + 1);
w.t += 5; await c.hotOnce(); assert.equal(w.calls.length, n + 1);

// horizont nad 48 h: aj zoznam po zajtrajšku (raz za 5 min)
w = world(handler, {cfg: {doxx_hours: 72}}); c = new DoxxCollector(w.d);
await c.round(); assert.equal(w.calls.length, 3); assert.match(String(w.calls[2].body.date), /^\d{4}-\d\d-\d\d$/);
w.t += 31; await c.round(); assert.equal(w.calls.length, 5);

// strop sa nedá zvýšiť; po 403 30 min stop a 0,9/s, najmenej 0,5/s
assert.equal(new DoxxCollector(world(handler, {cfg: {doxx_rps: 5}}).d).rate, 1.2);
w = world(() => 403); c = new DoxxCollector(w.d);
await c.round();
assert.ok(c.blocked()); assert.ok(Math.abs(c.cap - 0.9) < 1e-9); assert.equal(w.calls.length, 1);
assert.ok(w.sent.some(x => x.url === DOXX_ORIGIN + '/__surebet_blocked' && x.data.status === 403));
assert.equal(new DoxxCollector(world(handler, {state: {cap: 0.1}}).d).rate, 0.5);
console.log('doxx: všetky testy prešli ✅');
