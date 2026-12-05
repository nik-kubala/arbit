// Testy nových pravidiel zberu bez siete a bez Chrome: fronta odosielania (413 = deliť dávku), plan.disabled
// (stránka sa nezbiera), collect_all (posiela sa surová odpoveď) a 401/HTML (hlásenie bráne). Spustenie: node test-flush.mjs
import assert from 'node:assert/strict';
import zlib from 'node:zlib';
import {createQueue} from './queue.mjs';
import {NikeCollector} from './nike.mjs';
import {TipsportCollector, TIPSPORT_ORIGIN, LIST_PATH} from './tipsport.mjs';
import {StakeCollector, fixtures} from './stake.mjs';

// --- fronta: 413 sa delí (zahodí sa len sama príliš veľká položka), 5xx sa skúsi znova, 200 sa prijme
function queueWith(responses) {
  const w = {t: 1000, said: [], calls: []};
  const api = async (path, init) => {
    w.calls.push({path, headers: init.headers, items: JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items});
    const r = responses.shift() || {ok: true, status: 200};
    if (r instanceof Error) throw r;
    return r;
  };
  const {up, flush} = createQueue({api, now: () => w.t, say: (...a) => w.said.push(a.join(' '))});
  w.up = up; w.flush = flush;
  return w;
}
let w = queueWith([{ok: false, status: 413}, {ok: false, status: 413}, {ok: false, status: 413}]);
w.up.queue.push({url: 'https://www.nike.sk/x', n: 1}, {url: 'https://www.nike.sk/y', n: 2});
await w.flush();
assert.equal(w.up.queue.length, 0, '413: príliš veľké sú aj obe polovice -> zahodia sa, neopakujú sa');
assert.equal(w.calls.length, 3, 'príliš veľká dávka sa skúsi po poloviciach (nie znova ako celok)');
assert.equal(w.up.errors, 1); assert.equal(w.up.error, 'HTTP 413'); assert.equal(w.up.last, 0, '413 nie je úspešné odovzdanie');
assert.ok(w.said.some(s => /HTTP 413/.test(s)));

// 413 na dávku, kde je príliš veľká len jedna položka: polovice sa delia ďalej, ostatné položky sa doručia
// (inak by jedna obria snímka po výpadku ticho zmazala všetko, čo sa do dávky dostalo s ňou).
{
  const w2 = {t: 1000, said: [], calls: []};
  const api = async (path, init) => {
    const items = JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items;
    w2.calls.push(items.map(i => i.n));
    return items.some(i => i.big) ? {ok: false, status: 413} : {ok: true, status: 200};
  };
  const {up, flush} = createQueue({api, now: () => w2.t, say: (...a) => w2.said.push(a.join(' '))});
  up.queue.push({n: 1, big: true}, {n: 2}, {n: 3}, {n: 4});
  await flush();
  assert.deepEqual(w2.calls, [[1, 2, 3, 4], [1, 2], [1], [2], [3, 4]], 'delí sa na polovice, až kým neostane jediná príliš veľká položka');
  assert.equal(up.queue.length, 0, 'prijateľné položky sa doručili (neopakujú sa)');
  assert.equal(up.errors, 1); assert.equal(up.error, 'HTTP 413');
  const sigs = w2.calls.map(c => c.join(','));
  assert.equal(new Set(sigs).size, sigs.length, 'tá istá odmietnutá dávka sa nikdy neposiela znova');
  assert.ok(w2.said.some(s => /HTTP 413/.test(s)));
}

// 413 a potom výpadok pri prvej polovici: obe polovice sa vrátia do fronty v pôvodnom poradí (nič sa nestratí)
w = queueWith([{ok: false, status: 413}, new Error('fetch failed')]);
w.up.queue.push({n: 1}, {n: 2}, {n: 3}, {n: 4}, {n: 5});
await w.flush();
assert.deepEqual(w.up.queue.map(i => i.n), [1, 2, 3, 4, 5], 'výpadok počas delenia nezahodí druhú polovicu');
assert.equal(w.calls.length, 2); assert.equal(w.up.error, 'network');

w = queueWith([{ok: false, status: 500}]);
w.up.queue.push({url: 'https://www.nike.sk/x'});
await w.flush();
assert.equal(w.up.queue.length, 1, 'iná chyba servera: dávka sa vráti do fronty');
assert.equal(w.up.error, 'HTTP 500'); assert.equal(w.up.errors, 1);

w = queueWith([new Error('fetch failed')]);
w.up.queue.push({url: 'https://www.nike.sk/x'});
await w.flush();
assert.equal(w.up.queue.length, 1); assert.equal(w.up.error, 'network');

w = queueWith([{ok: true, status: 200}]);
w.up.queue.push({url: 'https://www.nike.sk/x'});
await w.flush();
assert.equal(w.up.queue.length, 0); assert.equal(w.up.error, ''); assert.equal(w.up.last, 1000);
assert.equal(w.calls[0].items.length, 1, 'na /api/ingest ide dávka v gzip obale');

// Pomalý, ale úspešný POST: ďalšie položky sa nesmú hromadiť bez stropu (inak pamäť rastie donekonečna,
// lebo `keep` sa predtým uplatňoval iba pri vrátení neodoslaných položiek po chybe).
{
  let finish; let slow = true;
  const w3 = {t: 1000, said: []};
  const api = () => (slow ? new Promise(r => { finish = () => { slow = false; r({ok: true, status: 200}); }; })
    : Promise.resolve({ok: true, status: 200}));
  const q = createQueue({api, now: () => w3.t, say: (...a) => w3.said.push(a.join(' ')), keep: 10, size: 3});
  q.up.queue.push({n: 0});
  const running = q.flush();                     // POST visí (pomalý server), fronta sa plní ďalej
  for (let i = 1; i <= 350; i++) { q.up.queue.push({n: i}); q.flush(); }
  assert.equal(q.up.queue.length, 10, 'fronta je ohraničená aj počas pomalého úspešného POSTu');
  assert.deepEqual(q.up.queue.map(i => i.n), Array.from({length: 10}, (_, k) => 341 + k), 'zahadzujú sa najstaršie');
  assert.equal(q.up.dropped, 340, 'zahodené položky sa počítajú');
  assert.ok(w3.said.some(s => /strop/.test(s)), 'zahodenie je v logu');
  finish(); await running;
  assert.equal(q.up.last, 1000, 'úspešný POST sa počíta ako odovzdanie');
  while (q.up.queue.length) await q.flush();
  assert.equal(q.up.queue.length, 0, 'ďalším flushom sa fronta vyprázdni');
  assert.equal(q.up.bytes, 0, 'bajty odídených položiek sa odpočítajú');
}

// Bajtový strop: pár veľkých snímok nesmie držať desiatky MiB, keď server nestíha.
{
  const q = createQueue({api: async () => ({ok: true, status: 200}), now: () => 1000, keep: 100, bytes: 4096});
  for (let i = 0; i < 40; i++) q.up.queue.push({n: i, data: 'x'.repeat(500)});
  assert.ok(q.up.bytes <= 4096, 'bajtový strop drží: ' + q.up.bytes);
  assert.ok(q.up.dropped > 0 && q.up.queue.length > 0);
  assert.equal(q.up.queue[0].n, 40 - q.up.queue.length, 'zvyšok sú najnovšie položky');
}

// Nadrozmerná jednotlivá položka nesmie vyradiť ani vytlačiť prijateľné položky.
{
  const {up} = createQueue({api: async () => ({ok: true, status: 200}), now: () => 1000, bytes: 100});
  up.queue.push({n: 1}, {n: 2, data: 'x'.repeat(200)});
  assert.deepEqual([...up.queue], [{n: 1}]);
  assert.equal(up.dropped, 1);
}

// Počas neúspešného POSTu sa fronta zaplnila; vrátená položka je najstaršia a jej strata sa počíta.
{
  let fail;
  const {up, flush} = createQueue({api: () => new Promise((_, reject) => { fail = reject; }),
    now: () => 1000, keep: 2});
  up.queue.push({n: 1});
  const running = flush();
  up.queue.push({n: 2}, {n: 3});
  fail(new Error('fetch failed'));
  await running;
  assert.deepEqual(up.queue.map(i => i.n), [2, 3]);
  assert.equal(up.dropped, 1);
}

// --- spoločný svet zberača Niké (všetko okolie cez `d`, bez Chrome)
const rawList = JSON.stringify({hasMoreBets: false, maxBoxOrder: '', sportEvents: [{sportEventId: '77', sportId: 1, participants: 'A - B'}],
  markets: [{marketId: 9, name: 'Neznámy trh'}], bets: [{betId: 'b1', marketId: 9, sportEventId: '77', selectionGrid: []}], extra: 'raw'});
function nikeWorld(handler, cfg = {}) {
  const w = {t: 1000, sent: [], calls: [], said: [], plan: {at: 1000, wanted: {}, hot: {}}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => w.sent.push(item), plan: () => w.plan,
    say: (...a) => w.said.push(a.join(' ')), cfg, load: () => ({}), save: () => {},
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      w.calls.push(path); w.t += 0.5;
      const r = handler(path, w);
      return JSON.stringify(typeof r === 'string' ? {s: 200, t: r} : r);
    }};
  return w;
}
const LIST = '/api-gw/nikeone/v1/boxes/search/portal?menu=%2Ffutbal';

// plan.disabled: stránka sa nezbiera (žiadna požiadavka) a po odobratí z plánu pokračuje
let nw = nikeWorld(() => rawList, {nike_rps: 10, nike_round_sec: 5});
nw.plan = {at: nw.t, disabled: ['nike'], wanted: {}, hot: {}};
let col = new NikeCollector(nw.d);
assert.ok(col.blocked(), 'plan.disabled: stránka je mimo hry');
assert.equal(await col.get(LIST), null);
assert.equal(nw.calls.length, 0, 'zakázaná stránka: ani jedna požiadavka');
nw.plan.disabled = ['doxxbet'];
assert.ok(!col.blocked(), 'odobratie z plan.disabled zber obnoví');

// Miestny zákaz / ukončenie programu (`d.off` z main.mjs) musí zastaviť aj bežiaci zberač – inak by po zápise
// zákazu pokračoval v požiadavkách (kontrola `off` je inak len na začiatku slučky zberača).
nw.d.off = () => true;
assert.ok(col.blocked(), 'd.off: zberač stojí aj bez plan.disabled');
assert.equal(await col.get(LIST), null);
assert.equal(nw.calls.length, 0, 'd.off: ani jedna požiadavka');
nw.d.off = () => false;
assert.ok(!col.blocked(), 'odobratie zákazu (d.off) zber obnoví');

// Zákaz, ktorý príde počas čakania na tempo, sa kontroluje znova – požiadavka sa už neposiela.
{
  let za = false, calls = 0;
  const w2 = {t: 1000, sent: [], plan: {at: 1000, disabled: [], wanted: {}, hot: {}}};
  const d2 = {now: () => w2.t, sleep: async ms => { w2.t += ms / 1000; za = true; }, upload: async i => w2.sent.push(i), plan: () => w2.plan,
    say: () => {}, cfg: {nike_rps: 1}, load: () => ({}), save: () => {}, off: () => za,
    evalAsync: async () => { calls++; return JSON.stringify({s: 200, t: rawList}); }};
  const c2 = new NikeCollector(d2);
  await c2.get(LIST);
  assert.equal(calls, 1);
  za = false;
  assert.equal(await c2.get(LIST), null);
  assert.equal(calls, 1, 'zákaz počas čakania: druhá požiadavka sa neposiela');
}

// collect_all: na server ide surová odpoveď (bez orezania na známe trhy)
nw = nikeWorld(() => rawList);
col = new NikeCollector(nw.d);
await col.get(LIST);
assert.equal(nw.sent[0].data.extra, undefined, 'bez collect_all sa neznáme polia (aj trhy) zahodia');
assert.equal(nw.sent[0].data.markets.length, 0);
nw = nikeWorld(() => rawList, {collect_all: true});
col = new NikeCollector(nw.d);
await col.get(LIST);
assert.equal(nw.sent[0].data.extra, 'raw', 'collect_all ponechá surové polia');
assert.equal(nw.sent[0].data.markets.length, 1);
assert.ok(nw.sent[0].captured_at > 0, 'čas zachytenia ide so záznamom');

// 401 a HTML (overovacia stránka) → hlásenie `__surebet_blocked` bráne
nw = nikeWorld(() => ({s: 401}));
col = new NikeCollector(nw.d);
await col.get(LIST);
assert.equal(nw.sent.length, 1); assert.equal(nw.sent[0].url, 'https://www.nike.sk/__surebet_blocked');
assert.equal(nw.sent[0].data.status, 401); assert.ok(col.blocked());

nw = nikeWorld(() => ({s: 200, t: '<!doctype html><html><body>Just a moment...</body></html>'}));
col = new NikeCollector(nw.d);
await col.get(LIST);
assert.equal(nw.sent.length, 1); assert.equal(nw.sent[0].data.status, 'challenge');
await col.get(LIST);
assert.equal(nw.sent.length, 1, 'hlásenie sa neopakuje pri každej požiadavke');

// Odpovede, ktoré už bežali v okamihu STOP, môžu predĺžiť pauzu, nie prepísať dôvod zákazu.
{
  const responses = [], state = {};
  nw = nikeWorld(() => rawList, {nike_rps: 10});
  nw.d.evalAsync = () => new Promise(resolve => responses.push(x => resolve(JSON.stringify(x))));
  nw.d.save = patch => Object.assign(state, patch);
  col = new NikeCollector(nw.d);
  const requests = [col.get(LIST), col.get(LIST)];
  await new Promise(resolve => setImmediate(resolve));
  responses[0]({s: 403});
  await requests[0];
  responses[1]({s: 429, retry: '3600'});
  await requests[1];
  assert.equal(nw.sent.length, 1);
  assert.equal(nw.sent[0].data.status, 403);
  assert.ok(state.blockedUntil >= nw.t + 3600);
}

nw = nikeWorld(() => rawList);
nw.d.evalAsync = async () => { throw Object.assign(new Error('zatvorená karta'), {code: 'CDP_NOT_SENT'}); };
col = new NikeCollector(nw.d);
for (let i = 0; i < 3; i++) await col.get(LIST);
assert.equal(col.state().adaptive_rate.sample_count, 0);
assert.equal(col.state().adaptive_rate.backoff_until, null);

// Tipsport: nepovolený zdroj neodošle požiadavku; Gateway dostane surovú odpoveď s pôvodom.
const tw = {t: 1000, sent: [], said: [], plan: {at: 1000, disabled: ['tipsport'], wanted: {}, hot: {}}};
const tpRaw = JSON.stringify({offerSuperSports: [{id: 16, extra: 'raw-ss', tabs: [{extra: 'tab0',
  offerCompetitionAnnuals: [{name: 'L', matches: [{id: 5, extra: 'raw-m', oppRows: [{extra: 'raw-r', oppsTab: [{label: '1', odd: 2.5, extra: 'raw-o'}]}]}]}]}]}], extra: 'raw'});
const td = {now: () => tw.t, sleep: async ms => { tw.t += ms / 1000; tw.duringWait?.(); }, upload: async item => tw.sent.push(item), plan: () => tw.plan,
  verify: () => ({}), say: (...a) => tw.said.push(a.join(' ')), cfg: {}, load: () => ({}), save: () => {},
  bookConfig: {operator_desired_max_rps: 10, technical_max_rps: 10, effective_ceiling_rps: 10, initial_rps: 0.5},
  evalAsync: async () => JSON.stringify({s: 200, t: tpRaw})};
const tc = new TipsportCollector(td);
assert.ok(tc.blocked(), 'Tipsport podľa plan.disabled stojí');
assert.equal((await tc.runDiscovery()).outcome, 'no_request');
tw.plan.disabled = [];
await tc.runDiscovery();
assert.equal(tw.sent[0].data.extra, 'raw', 'collect_all: surový zoznam');
assert.equal(tw.sent[0].data.offerSuperSports[0].extra, 'raw-ss');
assert.equal(tw.sent[0].url, TIPSPORT_ORIGIN + LIST_PATH);
const envelope = JSON.parse(tw.sent[0].body);
assert.ok(envelope.request_started_at <= tw.sent[0].captured_at);

// Zákaz, ktorý príde počas čakania na tempo, sa kontroluje znova: požiadavka sa už neposiela.
{
  let toff = false, evals = 0;
  const origEval = td.evalAsync;
  td.evalAsync = async e => { evals++; return origEval(e); };
  td.off = () => toff;
  tw.duringWait = () => { toff = true; };
  assert.equal((await tc.runDiscovery()).outcome, 'no_request');
  assert.equal(evals, 0, 'zákaz počas čakania: Tipsport požiadavku nepošle');
}

// --- Stake: collect_all nevypúšťa trhy, ktoré nie sú v KEEP
const tour = {fixtureList: [{slug: 'a-b', data: {__typename: 'SportFixtureDataMatch', startTime: '2026-11-24T20:00:00Z',
    teams: [{name: 'A', qualifier: 'home'}, {name: 'B', qualifier: 'away'}]},
  group: [{templates: [{extId: '1', markets: [{specifiers: '', status: 'active', outcomes: [{extId: '1', odds: 2.0, active: true}]}]},
    {extId: '999', markets: [{specifiers: '', status: 'active', outcomes: [{extId: '9', odds: 3.0, active: true}]}]}]}]}]};
assert.equal(fixtures(tour, 'soccer', false).length, 1);
assert.equal(fixtures(tour, 'soccer', false)[0].m.length, 1, 'bez collect_all len trhy zo zoznamu KEEP');
assert.equal(fixtures(tour, 'soccer', false, true)[0].m.length, 2, 'collect_all ponechá všetky trhy');
assert.equal(fixtures(tour, 'soccer', true, true)[0].m.length, 0, 'ľahký zoznam kurzov nemá');

// --- Stake: odrezaná stránka (limit 50) sa nesmie tváriť ako úplná snímka
// Zberač posiela v `rows` surový počet riadkov `fixtureList`, aby server poznal odrezanú stránku.
const kept = {fixtureList: [tour.fixtureList[0], {slug: 'BAD SLUG', data: {__typename: 'SportFixtureDataMatch'},
  group: []}]};
const sw0 = {t: 1000, sent: [], said: [], plan: {at: 1000, wanted: {}, hot: {}}};
sw0.d = {now: () => sw0.t, sleep: async ms => { sw0.t += ms / 1000; }, upload: async i => sw0.sent.push(i),
  plan: () => sw0.plan, say: (...a) => sw0.said.push(a.join(' ')), cfg: {stake_rps: 10}, load: () => ({}), save: () => {},
  evalAsync: async () => JSON.stringify({s: 200, t: JSON.stringify({data: {slugTournament: kept}})})};
const sc0 = new StakeCollector(sw0.d);
await sc0.light('soccer', 'england/premier-league');
assert.equal(sw0.sent.length, 1);
assert.equal(sw0.sent[0].data.rows, 2, 'rows = surový počet riadkov fixtureList pred filtrovaním');
assert.equal(sw0.sent[0].data.fx.length, 1, 'neplatný riadok sa filtruje');
assert.equal(sw0.sent[0].data.light, true);
await sc0.full('soccer', 'england/premier-league');
assert.equal(sw0.sent[1].data.rows, 2);
assert.equal(sw0.sent[1].data.light, false);

// --- Stake: odpoveď bez `fixtureList` (null alebo mimo poľa) NIE je prázdny turnaj. So `rows: 0` by server
// vyhodnotil snímok ako úplný a zmazal kurzy turnaja, preto sa taká odpoveď neposiela (fail closed).
{
  const sw1 = {t: 1000, sent: [], said: [], plan: {at: 1000, wanted: {}, hot: {}}};
  sw1.d = {now: () => sw1.t, sleep: async ms => { sw1.t += ms / 1000; }, upload: async i => sw1.sent.push(i),
    plan: () => sw1.plan, say: (...a) => sw1.said.push(a.join(' ')), cfg: {stake_rps: 10}, load: () => ({}), save: () => {},
    evalAsync: async () => JSON.stringify({s: 200, t: JSON.stringify({data: {slugTournament: {fixtureList: null}}})})};
  const sc1 = new StakeCollector(sw1.d);
  await sc1.light('soccer', 'england/premier-league');
  await sc1.full('soccer', 'england/premier-league');
  assert.equal(sw1.sent.length, 0, 'chýbajúci fixtureList sa neposiela (rows: 0 by zmazalo kurzy turnaja)');
  assert.equal(sc1.stat.fail, 2);
  // prázdny (ale platný) zoznam sa posiela ako doteraz – turnaj naozaj nemá zápasy
  sw1.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({data: {slugTournament: {fixtureList: []}}})});
  await sc1.light('soccer', 'england/premier-league');
  assert.equal(sw1.sent.length, 1); assert.equal(sw1.sent[0].data.rows, 0); assert.deepEqual(sw1.sent[0].data.fx, []);
}
const sw = nikeWorld(() => '{}', {collect_all: true});
sw.plan = {at: sw.t, disabled: ['stake'], wanted: {stake: ['soccer|england/premier-league']}, hot: {}};
const sc = new StakeCollector(sw.d);
assert.ok(sc.blocked(), 'Stake podľa plan.disabled nezbiera');
assert.equal(await sc.gql('query D', {}), null);
assert.equal(sw.calls.length, 0, 'zakázaný Stake: ani jedna požiadavka');
assert.deepEqual(sc.wanted(), ['soccer|england/premier-league']);

console.log('test-flush.mjs: OK');
