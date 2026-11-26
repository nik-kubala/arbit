// Testy zberača Stake bez siete a bez Chrome: atrapa GraphQL odpovedá na telo požiadavky.
// Pokrývajú autonómnu rotáciu plných kurzov (bez plánu), strop turnajov za okno, stránkovanie
// `fixtureList(offset)` a presne dnešné správanie panela (bez plánu brány: žiadny offset, žiadne `page`).
import assert from 'node:assert/strict';
import {StakeCollector, Q_LIGHT, Q_FULL, Q_LIGHT_P, Q_FULL_P, PAGE, STAKE_ORIGIN} from './stake.mjs';

const START = 1795542300000;
const fixture = (i, priced = false) => ({
  slug: `4700${String(i).padStart(4, '0')}-home-away`,
  data: {__typename: 'SportFixtureDataMatch', startTime: new Date(START + i * 60000).toISOString(),
    teams: [{name: 'Home ' + i, qualifier: 'home'}, {name: 'Away ' + i, qualifier: 'away'}]},
  group: priced ? [{name: 'main', templates: [{extId: '1', markets: [{extId: '1', specifiers: '', status: 'active',
    outcomes: [{extId: '1', odds: 2.1, active: true}, {extId: '2', odds: 3.6, active: true},
      {extId: '3', odds: 3.4, active: true}]}]}]}] : [],
});
const discover = (...paths) => ({data: {slugSport: {categoryList: [...new Set(paths.map(p => p.split('/')[0]))].map(cat => ({
  slug: cat, tournamentList: paths.filter(p => p.startsWith(cat + '/')).map(p => ({slug: p.split('/')[1], fixtureCount: 2}))}))}}});
const list = (rows, priced = false) => ({data: {slugTournament: {fixtureList: rows.map(i => fixture(i, priced))}}});

function world(handler, cfg = {}, plan = {at: 5000, wanted: {stake: []}}) {
  const w = {t: 5000, sent: [], calls: [], plan};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); },
    plan: () => w.plan, say: () => {}, cfg: {stake_rps: 5, stake_disc_sec: 120, stake_light_sec: 120,
      stake_full_sec: 20, stake_all_sec: 900, stake_full_batch: 2, stake_pages: 3, stake_sports: ['soccer'], ...cfg},
    load: () => ({}), save: () => {},
    evalAsync: async expr => {
      const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
      w.calls.push({query: body.query, vars: body.variables, t: w.t});
      const r = handler(body.query, body.variables, w);
      return typeof r === 'number' ? JSON.stringify({s: r}) : JSON.stringify({s: 200, t: JSON.stringify(r)});
    }};
  return w;
}
const isFull = query => query.includes('groups');
const fulls = w => w.sent.filter(x => x.data && x.data.light === false);
const lights = w => w.sent.filter(x => x.data && x.data.light === true);

// stránkované varianty líšia sa len `offset`; panel použije presne dnešné dotazy (bez offsetu)
assert.ok(!Q_LIGHT.includes('offset') && !Q_FULL.includes('offset'));
assert.ok(Q_LIGHT_P.includes('offset: $offset') && Q_FULL_P.includes('offset: $offset') && PAGE === 50);

// 1. panel (bez plánu brány): dnešné správanie – žiadne plné kurzy bez plánu, žiadne stránkovanie
let w = world((q, v) => (/slugSport/.test(q) ? discover('a/x', 'a/y') : list([1])),
  {}, {at: 5000, wanted: {stake: []}});
let c = new StakeCollector(w.d);
for (let i = 0; i < 10 && (await c.step()); i++);
assert.ok(w.calls.some(x => /slugSport/.test(x.query)), 'prehľad turnajov');
assert.equal(lights(w).length, 2, 'každý turnaj raz v ľahkom zozname');
assert.equal(fulls(w).length, 0, 'panel: bez wanted.stake sa plné kurzy nečítajú');
assert.ok(w.calls.every(x => !('offset' in x.vars)), 'panel: dotazy bez offsetu');
assert.ok(w.sent.every(x => !('page' in (x.data || {})) && !('pass' in (x.data || {}))), 'panel: bez stránkovacích polí');
assert.ok(w.sent.every(x => x.url === STAKE_ORIGIN + '/_api/v1/graphql' && x.data.rows === 1));

// 2. brána bez peerov: plné kurzy sa čítajú samé pre všetky objavené turnaje (rotácia)
w = world((q, v) => (/slugSport/.test(q) ? discover('a/x', 'a/y', 'a/z') : list([1, 2], isFull(q))),
  {}, {at: 5000, disabled: [], wanted: {stake: []}});
c = new StakeCollector(w.d);
assert.equal(await c.run(() => w.t > 5000 + 2400), 'stopped');
const autoPaths = [...new Set(fulls(w).map(x => x.data.path))].sort();
assert.deepEqual(autoPaths, ['a/x', 'a/y', 'a/z'], 'plné kurzy aj pre turnaje mimo plánu');
assert.ok(fulls(w).every(x => 'page' in x.data && 'more' in x.data && 'pass' in x.data), 'brána: stránkovacie polia');
assert.ok(fulls(w).every(x => x.data.fx.every(f => f.m.length)), 'brána: ceny prešli do odovzdávky');

// 3. strop turnajov za okno: batch=2 -> za okno `allSec` najviac 2 turnaje, potom ďalšie (najstaršie prvé)
w = world((q, v) => (/slugSport/.test(q) ? discover('a/1', 'a/2', 'a/3', 'a/4', 'a/5') : list([1], isFull(q))),
  {stake_full_batch: 2}, {at: 5000, disabled: [], wanted: {stake: []}});
c = new StakeCollector(w.d);
await c.run(() => w.t > 5000 + 850);
assert.deepEqual([...new Set(fulls(w).map(x => x.data.path))].sort(), ['a/1', 'a/2'], 'za prvé okno len 2 turnaje');
assert.equal(c.allCount, 2);
w.t += 60; await c.step();
assert.deepEqual([...new Set(fulls(w).map(x => x.data.path))].sort(), ['a/1', 'a/2', 'a/3'], 'ďalšie okno: ďalší najstarší');
await c.step();
assert.deepEqual([...new Set(fulls(w).map(x => x.data.path))].sort(), ['a/1', 'a/2', 'a/3', 'a/4'], 'v okne najviac batch=2');
assert.equal(w.calls.filter(x => isFull(x.query)).length, fulls(w).length, 'jedna požiadavka na stránku, žiadne skryté');

// 4. stránkovanie: prvá stránka overeným dotazom bez offsetu, plná stránka -> offset 50; krátka stránka prechod ukončí
w = world((q, v) => {
  if (/slugSport/.test(q)) return discover('a/x');
  if (!isFull(q)) return list([1]);
  return {data: {slugTournament: {fixtureList: !v.offset ? [1, 2, 3, PAGE - 3].map((i, k) => fixture(k, true)).concat(
    Array.from({length: PAGE - 4}, (_, k) => fixture(10 + k))) : [fixture(30), fixture(31)]}}};
}, {}, {at: 5000, disabled: [], wanted: {stake: ['soccer|a/x']}});
c = new StakeCollector(w.d);
for (let i = 0; i < 10 && (await c.step()); i++);
const paged = fulls(w).slice(0, 2);
assert.equal(paged.length, 2, 'dve stránky turnaja');
assert.deepEqual(paged.map(x => x.data.page), [0, 1]);
assert.deepEqual(paged.map(x => x.data.more), [true, false]);
assert.equal(paged[0].data.pass, paged[1].data.pass, 'rovnaký prechod');
assert.equal(paged[0].data.rows, PAGE);
assert.equal(paged[0].data.fx.length, PAGE);
assert.equal(paged[1].data.rows, 2);
assert.deepEqual(w.calls.filter(x => isFull(x.query)).map(x => x.vars.offset), [undefined, PAGE]);
assert.ok(!w.calls.find(x => isFull(x.query)).query.includes('offset'), 'prvá stránka bez argumentu offset');

// 5. strop strán: posledná stránka plná -> všetky `more: true` (server nič nemaže, prechod sa nespojí)
w = world((q, v) => {
  if (/slugSport/.test(q)) return discover('a/x');
  if (!isFull(q)) return list([1]);
  return {data: {slugTournament: {fixtureList: Array.from({length: PAGE}, (_, k) => fixture((v.offset || 0) + k))}}};
}, {stake_pages: 3}, {at: 5000, disabled: [], wanted: {stake: ['soccer|a/x']}});
c = new StakeCollector(w.d);
for (let i = 0; i < 12 && (await c.step()); i++);
const capped = fulls(w);
assert.equal(capped.length, 3, 'strop `stake_pages`');
assert.deepEqual(capped.map(x => x.data.page), [0, 1, 2]);
assert.ok(capped.every(x => x.data.more === true && x.data.rows === PAGE), 'neukončený prechod = more: true');

// 6. fair share: 30 prioritných turnajov po 2 strany pri 2 req/s je splatných stále (60 požiadaviek za 30 s
// > `stake_full_sec` 20 s), takže bez striedania sa katalóg ani rotácia nikdy nedostanú na rad.
{
  const paths = Array.from({length: 30}, (_, i) => 'a/t' + i);          // prioritné turnaje z plánu
  const others = Array.from({length: 10}, (_, i) => 'a/r' + i);         // mimo plánu = práca rotácie
  const wf = world((q, v) => {
    if (/slugSport/.test(q)) return discover(...paths, ...others);
    if (!isFull(q)) return list([1]);
    return {data: {slugTournament: {fixtureList: Array.from({length: PAGE}, (_, k) => fixture((v.offset || 0) + k, true))}}};
  }, {stake_rps: 2, stake_full_sec: 20, stake_disc_sec: 120, stake_light_sec: 120, stake_all_sec: 600,
    stake_full_batch: 12, stake_pages: 2},
  {at: 5000, disabled: [], wanted: {stake: paths.map(p => 'soccer|' + p)}});
  const cf = new StakeCollector(wf.d);
  await cf.run(() => wf.t > 5000 + 600);
  const disc = wf.calls.filter(q => /slugSport/.test(q.query)).length;
  const light = lights(wf).length;
  const requests = wf.calls.length;
  assert.ok(disc > 0, 'prehľad turnajov (katalóg) musí dostať čas aj pri stále splatnej priorite: ' + disc);
  assert.ok(light > 0, 'ľahké zoznamy musia dostať čas: ' + light);
  const rot = fulls(wf).filter(x => others.includes(x.data.path)).length;
  assert.ok(rot > 0, 'autonómna rotácia (turnaje mimo plánu) musí dostať čas: ' + rot);
  const wanted = new Set(paths);
  assert.ok(fulls(wf).some(x => wanted.has(x.data.path)), 'prioritné plné kurzy sa naďalej čítajú');
  assert.ok(requests < 600 * 2 + 40, 'striedanie nezvyšuje tempo požiadaviek: ' + requests);
}

console.log('stake: všetky testy prešli ✅');
