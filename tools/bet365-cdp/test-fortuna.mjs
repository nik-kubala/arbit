// Testy zberača Fortuny bez siete a bez Chrome.
import assert from 'node:assert/strict';
import {FortunaCollector, trimFortuna, matchesPath, overviewPath, detailPath, fetchExpression, API, FORTUNA_ORIGIN} from './fortuna.mjs';

function world(handler, extra = {}) {
  const w = {t: 1e6, sent: [], calls: [], saved: null, plan: {at: 1e6, wanted: {fortuna: [], nike: ['zle']}, hot: {fortuna: []}}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); }, plan: () => w.plan, say: () => {},
    cfg: {fortuna_rps: 5, fortuna_round_sec: 10, ...extra.cfg}, load: () => extra.state || {}, save: o => { w.saved = o; },
    evalAsync: async expr => {
      const url = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      assert.ok(url.startsWith(API));
      const path = url.slice(API.length);
      w.calls.push({path, t: w.t});
      const r = await handler(path, w);
      return JSON.stringify(typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)});
    }};
  return w;
}
const H = 3600e3;
const fixtures = (w, sid, page) => sid === 'ufo:sprt:00' && page === 0 ? {pagingInfo: {hasNext: true}, fixtures: [{id: 'ufo:mtch:long', kind: 'PREMATCH', startDatetime: w.t * 1000 + 400 * H}]}
  : sid === 'ufo:sprt:00' && page === 1 ? {pagingInfo: {hasNext: false}, fixtures: [
      {id: 'ufo:mtch:a', kind: 'PREMATCH', startDatetime: w.t * 1000 + 2 * H}, {id: 'ufo:mtch:b', kind: 'PREMATCH', startDatetime: w.t * 1000 + 30 * H},
      {id: 'ufo:mtch:far', kind: 'PREMATCH', startDatetime: w.t * 1000 + 100 * H}, {id: 'ufo:mtch:live', kind: 'LIVE', startDatetime: w.t * 1000 + H},
      {id: 'ufo:mtch:old', kind: 'PREMATCH', startDatetime: w.t * 1000 - H}]}
  : sid === 'ufo:sprt:0x' ? {pagingInfo: {hasNext: false}, fixtures: [{id: 'ufo:mtch:t', kind: 'PREMATCH', startDatetime: w.t * 1000 + 3 * H}]}
  : {pagingInfo: {hasNext: false}, fixtures: []};
const markets = [{marketTypeName: 'Počet gólov', x: 1}, {marketTypeName: 'Presný výsledok'}, {name: 'Handicap -1.5'}];
const handler = (path, w) => {
  const m = /sport\/([^/]+)\/matches.*page=(\d+)/.exec(path);
  if (m) return fixtures(w, m[1], Number(m[2]));
  if (/overview/.test(path)) return {'ufo:mtch:a': markets};
  if (/\/fixture\//.test(path)) return markets;
  return 404;
};

assert.deepEqual(trimFortuna(detailPath('x'), markets).length, 2);
assert.deepEqual(trimFortuna(overviewPath(['x']), {x: markets}).x.length, 2);
assert.deepEqual(trimFortuna(matchesPath('s', 0), {fixtures: [1]}), {fixtures: [1]});
// 11. 11. 2026: ďalšie futbalové trhy – výsledok 1. polčasu, bez remízy, góly jedného tímu (polčasové góly tímu a rohy nie)
assert.deepEqual(trimFortuna(detailPath('x'), ['Výsledok 1. polčasu', 'Výsledok zápasu bez remízy', 'Anglicko počet gólov', '1. polčas: Anglicko počet gólov',
  'Anglicko počet rohových kopov v zápase', 'Hráč - počet striel'].map(n => ({marketTypeName: n}))).map(m => m.marketTypeName), ['Výsledok 1. polčasu', 'Výsledok zápasu bez remízy', 'Anglicko počet gólov']);
assert.equal(detailPath('ufo:mtch:a'), '/markets/api/v1_0/fixture/ufo%3Amtch%3Aa/markets');
assert.ok(fetchExpression('/x').includes('ifortuna\\.sk') && fetchExpression('/x').includes(API + '/x'));

let w = world(handler);
w.plan.wanted.fortuna = ['ufo:mtch:b', 'ufo:mtch:neznamy'];
let c = new FortunaCollector(w.d);
assert.equal(c.site, 'fortuna'); assert.equal(c.hours, 168); assert.equal(c.rate, 5);
await c.round();
const paths = w.calls.map(x => x.path);
assert.equal(paths.filter(p => /\/matches\?/.test(p)).length, 5, 'futbal 2 strany (prvá bez zápasov v okne nekončí zoznam) + 3 športy');
assert.equal(c.stat.events, 4, 'a, b, far, t – bez live, začatých a dlhodobých');
const ov = paths.filter(p => /overview/.test(p)).map(p => decodeURIComponent(p.split('fixtureIds=')[1]));
assert.deepEqual(ov, ['ufo:mtch:a,ufo:mtch:b,ufo:mtch:t', 'ufo:mtch:far'], 'blízke hlavné trhy, potom vzdialené');
const det = paths.filter(p => /\/fixture\//.test(p)).map(p => decodeURIComponent(p.split('/fixture/')[1].split('/')[0]));
assert.deepEqual(det, ['ufo:mtch:b', 'ufo:mtch:a', 'ufo:mtch:far'], 'hľadaný, potom do 24 h, potom vzdialený; tenis detail nie; neznámy hľadaný nie');
assert.ok(w.sent.every(x => x.url.startsWith(API + '/') && x.body === null && x.captured_at > 0));
assert.equal(w.sent.find(x => /\/fixture\//.test(x.url)).data.length, 2, 'detail orezaný');
const ts = w.calls.map(x => x.t).sort((a, b) => a - b);
for (let i = 5; i < ts.length; i++) assert.ok(ts[i] - ts[i - 5] >= 1, 'najviac 5 požiadaviek za sekundu');

// ďalšie kolo hneď: nič nové (zoznam 60 s, prehľad 10 s, detaily 30/120/300 s)
let n = w.calls.length; await c.round(); assert.equal(w.calls.length, n);
w.t += 11; await c.round();
assert.deepEqual(w.calls.slice(n).map(x => /overview/.test(x.path)), [true], 'po 10 s len prehľad blízkych');
n = w.calls.length; w.t += 31; await c.round();
assert.ok(w.calls.slice(n).some(x => x.path === detailPath('ufo:mtch:b')), 'hľadaný po 30 s');
assert.ok(!w.calls.slice(n).some(x => x.path === detailPath('ufo:mtch:a')), 'ostatné až po 2 min');

// horúce zápasy každých 6 s
w.plan = {at: w.t, wanted: {fortuna: []}, hot: {fortuna: ['ufo:mtch:a']}};
n = w.calls.length; w.t += 7; await c.hotOnce(); assert.equal(w.calls.at(-1).path, detailPath('ufo:mtch:a'));
await c.hotOnce(); assert.equal(w.calls.length, n + 1);

// 403: 30 min stop, strop ×0,75, hlásenie pod adresou ifortuna.sk
w = world(() => 403); c = new FortunaCollector(w.d);
await c.round();
assert.ok(c.blocked()); assert.equal(c.cap, 3.75);
assert.ok(w.sent.some(x => x.url === FORTUNA_ORIGIN + '/__surebet_blocked' && x.data.status === 403));
assert.equal(w.calls.length, 1);

// stav pre panel
w = world(handler); c = new FortunaCollector(w.d);
let k = 0; assert.equal(await c.run(() => ++k > 3), 'stopped');
assert.ok(w.sent.some(x => x.url === FORTUNA_ORIGIN + '/__surebet_state' && x.data.site === 'fortuna'));
// Regresia: trimFortuna a matches() nesmú spadnúť pri nepoľových hodnotách overview, nečíselných menách ani null položkách.
{
  const ov = trimFortuna('/markets/api/v1_0/fixtures/markets/overview?fixtureIds=1',
    {a: 'not-array', b: 123, c: [null, {marketTypeName: 42}, {name: 'Výsledok zápasu'}]});
  assert.deepEqual(ov.a, []);
  assert.deepEqual(ov.b, []);
  assert.equal(ov.c.length, 1);
  const det = trimFortuna('/markets/api/v1_0/fixture/1/markets', [null, {marketTypeName: 99}, {name: 'Počet gólov'}]);
  assert.equal(det.length, 1);
  const fw = world(() => ({fixtures: [null, {kind: 'PREMATCH', id: 7, startDatetime: (1e6 + 3600) * 1000}], pagingInfo: {hasNext: false}}));
  const fc = new FortunaCollector(fw.d);
  await fc.matches();
  assert.ok(fc.fx.some(f => f.id === '7'));
}
console.log('fortuna: všetky testy prešli ✅');
