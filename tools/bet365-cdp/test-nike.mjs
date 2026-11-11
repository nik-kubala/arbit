// Testy zberača Niké bez siete a bez Chrome: atrapa stránky odpovedá na výrazy fetch.
import assert from 'node:assert/strict';
import {NikeCollector, trimNike, listPath, detailPath, days, fetchExpression, NIKE_ORIGIN} from './nike.mjs';

function world(handler, extra = {}) {
  const w = {t: 1000, sent: [], calls: [], saved: null, plan: {at: 1000, wanted: {nike: []}, hot: {nike: []}}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); }, plan: () => w.plan, say: () => {},
    cfg: {nike_rps: 5, nike_round_sec: 20, ...extra.cfg}, load: () => extra.state || {}, save: o => { w.saved = o; },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      w.calls.push({path, t: w.t});
      const r = await handler(path, w);
      return JSON.stringify(typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)});
    }};
  return w;
}
const page = (n, more, order) => ({hasMoreBets: more, maxBoxOrder: order, extra: 'x',
  sportEvents: Array.from({length: n}, (_, i) => ({sportEventId: 's' + i, participants: ['A', 'B'], expiration: 1, isLive: false, sportId: 1, tournamentName: 'L', junk: 1})),
  markets: [{marketId: 1, name: 'Zápas', z: 1}, {marketId: 2, name: 'Presný výsledok'}],
  bets: [{betId: 'b1', marketId: 1, sportEventId: 's0', header: [], selectionGrid: [], junk: 1}, {betId: 'b2', marketId: 2, sportEventId: 's0'}]});

// orezanie: len sledované trhy a polia
let t = trimNike(page(2, true, 7));
assert.deepEqual(t.markets, [{marketId: 1, name: 'Zápas'}]); assert.equal(t.bets.length, 1); assert.ok(!('junk' in t.bets[0]) && !('junk' in t.sportEvents[0]) && !('extra' in t));
assert.deepEqual(trimNike({a: 1}), {a: 1});
assert.deepEqual(trimNike({markets: [{marketId: 1, name: '1. polčas'}, {marketId: 2, name: '2.polčas'}], bets: [{betId: 'a', marketId: 1}, {betId: 'b', marketId: 2}]}).bets.map(b => b.betId), ['a']);   // 11. 11. 2026: výsledok 1. polčasu
assert.ok(listPath('2026-11-11', '%2Ffutbal', '').includes('date=2026-11-11&limit=50&live=false&menu=%2Ffutbal&minutes&order=&prematch=true'));
assert.equal(detailPath('a b'), '/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=a%20b');
assert.ok(fetchExpression('/x').includes('nike\\.sk'));
const d0 = new Date(2026, 10, 11, 10, 0, 0).getTime();
assert.deepEqual(days(d0, 32), ['2026-11-11', '2026-11-12']); assert.equal(days(d0, 40).length, 3);

// zoznamy: stránkovanie reťazca podľa maxBoxOrder, odoslanie v tvare rozšírenia, tempo najviac 5/s
let w = world(path => /search\/portal/.test(path) ? (/menu=%2Ffutbal/.test(path) && /order=&/.test(path) ? page(50, true, 50)
  : /order=50&/.test(path) ? page(10, false, 60) : page(0, false, 0)) : 404);
let c = new NikeCollector(w.d);
await c.lists();
const nDays = days(1000 * 1000, 32).length;
assert.equal(w.calls.length, nDays * 4 + nDays, 'každý deň × 4 športy + druhá strana futbalu');
assert.ok(w.sent.every(x => x.url.startsWith(NIKE_ORIGIN + '/api-gw/nikeone/v1/boxes/search/portal') && x.body === null && x.captured_at > 0 && x.data.sportEvents));
const ts = w.calls.map(x => x.t).sort((a, b) => a - b);
assert.ok(ts.every((x, i) => !i || x - ts[i - 1] >= 0.2), 'začiatky požiadaviek najmenej 0,2 s od seba (5/s)');

// detaily: hľadané zo servera, čerstvý sa neopakuje, horúci po 6 s
w = world(path => /extended/.test(path) ? page(1, false, 0) : page(0, false, 0));
w.plan.wanted.nike = ['11', '12', '11']; w.plan.hot.nike = ['12'];
c = new NikeCollector(w.d);
await c.details();
assert.deepEqual(w.calls.map(x => x.path), [detailPath('11'), detailPath('12')]);
await c.details(); assert.equal(w.calls.length, 2, 'čerstvý detail sa neopakuje');
w.t += 7; await c.hotOnce(); assert.equal(w.calls.length, 3); assert.equal(w.calls[2].path, detailPath('12'));
w.t += 21; await c.details(); assert.equal(w.calls.length, 5, 'po 20 s znova (prvých 60)');
w.plan.at = w.t - 100; w.t += 7; await c.hotOnce(); assert.equal(w.calls.length, 5, 'starý plán: horúce sa neobnovujú');

// blokovanie: 429 -> 30 min nič, strop 75 %, uložené, hlásenie pre panel
w = world(() => 429);
c = new NikeCollector(w.d);
assert.equal(await c.get('/api-gw/nikeone/v1/boxes/search/portal?x'), null);
assert.ok(c.blocked() && Math.abs(c.cap - 3.75) < 1e-9 && w.saved.blockedUntil > w.t + 1700);
assert.ok(w.sent[0].url.endsWith('/__surebet_blocked') && w.sent[0].data.status === 429);
const n = w.calls.length; await c.get('/x'); await c.lists(); assert.equal(w.calls.length, n, 'počas blokovania žiadna požiadavka');
// po reštarte programu blokovanie aj znížený strop platia ďalej
c = new NikeCollector(world(() => 200, {state: w.saved}).d); assert.ok(c.blocked() && c.rate === 3.75);

// chyba servera / zlá stránka nezhodí zber; karta mimo nike.sk -> slučka skončí s 'page'
w = world(() => 500); c = new NikeCollector(w.d);
assert.equal(await c.get('/x'), null); assert.equal(c.stat.fail, 1); assert.equal(w.sent.length, 0);
w = world(() => 0); w.d.evalAsync = async () => JSON.stringify({s: -2, h: 'example.com'}); c = new NikeCollector(w.d);
assert.equal(await c.run(() => false), 'page');
// slučka: stav pre panel každých 20 s, skončí pri zatvorení karty
w = world(path => page(0, false, 0)); c = new NikeCollector(w.d);
let stop = false; setTimeout(() => {}, 0);
const run = c.run(() => stop || w.t > 1045);
assert.equal(await run, 'stopped');
const states = w.sent.filter(x => x.url.endsWith('/__surebet_state'));
assert.ok(states.length >= 2 && states[0].data.site === 'nike' && states[0].data.leader === true && states.at(-1).data.rounds >= 1);
assert.ok(c.stat.rounds >= 2 && c.stat.lists > 0);
console.log('nike: všetky testy prešli ✅');
