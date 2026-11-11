// Test logiky samostatného automatu bez siete a bez Chrome: node tools/bet365-cdp/test.mjs
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {Planner, visit, runLane, readExpression, detailRoute, listRoute, listKey, listMarketOf, matchesRoute, freshPlan, safeTarget} from './core.mjs';

// --- adresy: len z čísel
const T = {event_id: '123', start: 5000, markets: ['h2h'], home: 'A', away: 'B'};
assert.equal(detailRoute(T, 'main'), 'https://www.365365104.com/#/AC/B1/C1/D8/E123/F3/I1/');
assert.equal(detailRoute(T, 'asian'), 'https://www.365365104.com/#/AC/B1/C1/D8/E123/F3/I3/');
assert.equal(detailRoute({...T, sport: 'tennis', comp: '77'}), 'https://www.365365104.com/#/AC/B13/C77/D8/E123/F8/I0/');
assert.equal(detailRoute({...T, sport: 'volleyball', comp: '9'}), 'https://www.365365104.com/#/AC/B91/C9/D19/E123/F19/');
assert.equal(detailRoute({...T, sport: 'tennis', comp: '7/../x'}), detailRoute(T, 'main'), 'zlé číslo súťaže sa do adresy nedostane');
for (const id of ['J99', 'E555', 'T21183109']) assert.equal(listKey(listRoute(id, 2002)), id);
assert.equal(listKey('https://evil.example/#/AC/B1/C1/D1002/E5/G40/'), null);
assert.ok(matchesRoute('https://www.365365104.com/#/AC/B1/C1/D8/E123/F3/I1/P5/', detailRoute(T, 'main')));
assert.ok(matchesRoute(listRoute('J99', 2002).replace('^', '%5E'), listRoute('J99', 2002)));
assert.ok(!matchesRoute('https://www.365365104.com/#/AC/B1/C1/D8/E124/F3/I1/', detailRoute(T, 'main')));
assert.ok(!safeTarget({...T, event_id: '12a'}));
assert.ok(freshPlan({at: 990, bet365: {enabled: true, version: 2}}, 1000));
assert.ok(!freshPlan({at: 900, bet365: {enabled: true, version: 2}}, 1000));

// --- plánovač
let t = 1000;
const plan = {at: 1000, bet365: {enabled: true, version: 2, lists: ['J99', 'T5', 'x'], list_sec: 60, list_markets: [],
  targets: [{...T, event_id: '1', priority: 1}, {...T, event_id: '2', priority: 2}],
  verify: [{...T, event_id: '9', verify_at: 995}]}};
let pl = new Planner(() => plan, () => t);
let j = pl.next('lists');
assert.equal(j.kind, 'verify', 'overenie tipu má prednosť aj v karte zoznamov');
assert.equal(pl.next('fast').target.event_id, '1', 'to isté overenie si druhá karta nevezme');
assert.equal(pl.next('lists').target, 'J99');
assert.equal(pl.next('lists').target, 'T5');
assert.equal(pl.next('lists').target.event_id, '2', 'bez splatného zoznamu pomáha s detailmi');
assert.equal(pl.next('fast'), null, 'všetko je rozrobené');
pl.finish(j, 'done');
assert.equal(pl.next('fast'), null, 'overený zápas sa hneď neopakuje');
plan.bet365.verify = [{...T, event_id: '9', verify_at: 1010}]; t = 1011;
assert.equal(pl.next('fast').kind, 'verify', 'nová žiadosť o overenie toho istého zápasu ide znova');
pl = new Planner(() => plan, () => t);
const first = pl.next('fast'); pl.finish(first, 'preempted');
assert.equal(pl.next('fast').target.event_id, '9', 'overenie prerušené zatvorením karty sa skúsi znova');
plan.bet365.verify = [];

// zoznamy aj pre ďalšie trhy: jedna stránka (1/X/2) a potom klik na záložku trhu (adresa sa zmení na iný kód G); tenis len víťaz
{
  const p3 = {at: 1000, bet365: {enabled: true, version: 2, lists: ['J5', 'T7'], list_sec: 60, targets: []}};
  const q = new Planner(() => p3, () => 1000), got = [];
  for (let x; (x = q.next('lists'));) got.push(x.target + ':' + x.markets.join(','));
  assert.deepEqual(got, ['J5:totals,btts,dc', 'T7:']);
  assert.equal(new Planner(() => p3, () => 1000).next('detail3').target, 'J5', 'tretia karta pomáha so zoznamami');
  assert.equal(new Planner(() => p3, () => 1000).next('fast'), null);
  assert.equal(listKey(listRoute('J5', 2002, 'btts')), 'J5'); assert.equal(listMarketOf(listRoute('J5', 2002, 'btts')), 'btts');
  assert.equal(listKey('https://www.365365104.com/#/AC/B1/C1/D1002/G999/J5/Q1/F^2002/'), null);
  // atrapa: klik na záložku prepne trh v adrese; „dvojitá šanca“ na stránke nie je
  let cur = 'h2h';
  const tab = fakeTab((n, url) => ({href: listRoute('J5', 2002, cur), visible: true, prev: [],
    list: {list: 'J5', ...(cur === 'h2h' ? {} : {market: cur}), rows: [{home: 'A', away: 'B'}, {home: 'C', away: 'D'}]}}));
  tab.onClick = expr => /celkový počet gólov/.test(expr) ? (cur = 'totals', 'clicked') : /obidva tímy/.test(expr) ? (cur = 'btts', 'clicked') : 'none';
  const dd = deps(tab);
  const r = await visit({kind: 'list', target: 'J5', markets: ['totals', 'btts', 'dc']}, dd);
  assert.equal(r.status, 'done'); assert.equal(r.rows, 2); assert.deepEqual(r.extra, {h2h: 2, totals: 2, btts: 2});
  assert.deepEqual(dd.sent.map(x => listMarketOf(x.url)), ['h2h', 'totals', 'btts']); assert.equal(tab.urls.length, 1, 'jedno načítanie stránky');
  assert.ok(dd.clock < 8, 'štyri trhy do 8 s');
  // po kliku stránka trh neprepla -> staré riadky 1/X/2 sa pod novým trhom neodošlú
  cur = 'h2h';
  const stuck = fakeTab((n, url) => ({href: listRoute('J5', 2002), visible: true, prev: [], list: {list: 'J5', rows: [{home: 'A', away: 'B'}]}}));
  stuck.onClick = () => 'clicked';
  const ds = deps(stuck);
  assert.equal((await visit({kind: 'list', target: 'J5', markets: ['totals']}, ds)).status, 'done'); assert.equal(ds.sent.length, 1);
}

// --- návšteva stránky s atrapou karty
function fakeTab(script) {       // script(n, expr) -> objekt odpovede stránky alebo výnimka
  let n = 0;
  return {closed: false, urls: [], async navigate(u) { this.urls.push(u); n = 0; }, tabbed: 0, async evaluate(expr) { if (this.onClick && /el\.click\(\)/.test(expr) && !/asian lines/.test(expr)) return this.onClick(expr);
    if (/asian lines/.test(expr)) { if (this.noTab) return 'none'; this.tabbed++; return 'clicked'; }
    const r = script(n++, this.tabbed ? this.urls.at(-1).replace(/I1\/$/, 'I9/') : this.urls.at(-1), expr); if (r instanceof Error) throw r; return JSON.stringify(r); }};
}
function deps(tab, extra = {}) {
  const d = {tab, domSrc: '/*dom*/', clock: 0, sent: [], period: 2002, now: () => d.clock, sleep: async ms => { d.clock += ms / 1000; },
    upload: async it => { d.sent.push(it); }, ...extra};
  return d;
}
const mk = (id, keys) => ({event_id: id, home: 'A', away: 'B', date_label: '11 nov 11:00', markets: keys.map(k => ({key: k, outcomes: {home: 2, away: 1.8}, observed_at: 1}))});
// detail: ceny pribudnú na 3. čítaní -> odošle hneď, skončí po 2,5 s
let d = deps(fakeTab((n, url) => ({href: url, visible: true, data: n < 2 ? null : mk('123', ['h2h']), prev: []})));
let r = await visit({kind: 'verify', target: T, phase: 'main'}, d);
assert.equal(r.status, 'done'); assert.equal(d.sent.length, 1); assert.equal(d.sent[0].data.event_id, '123');
assert.ok(d.clock >= 2.5 && d.clock < 4);
// stará stránka pod inou adresou sa nečíta
d = deps(fakeTab((n, url) => ({href: n < 4 ? 'https://www.365365104.com/#/AC/B1/C1/D8/E999/F3/I1/' : url, visible: true, data: mk(n < 4 ? '999' : '123', ['h2h']), prev: []})));
r = await visit({kind: 'detail', target: T, phase: 'main'}, d);
assert.equal(r.status, 'done'); assert.ok(d.sent.every(x => x.data.event_id === '123'), 'kurzy iného zápasu sa neodošlú');
// iný zápas v dátach pod správnou adresou sa neodošle
d = deps(fakeTab((n, url) => ({href: url, visible: true, data: mk('999', ['h2h']), prev: []})));
r = await visit({kind: 'detail', target: T, phase: 'main'}, d);
assert.equal(r.status, 'fail'); assert.equal(d.sent.length, 0);
// blokácia -> okamžitý STOP, nič sa neodošle
d = deps(fakeTab((n, url) => ({href: url, visible: true, data: null, blocked: true})));
assert.equal((await visit({kind: 'detail', target: T, phase: 'main'}, d)).status, 'blocked'); assert.equal(d.sent.length, 0);
// nedostupný zápas -> značka pre server
d = deps(fakeTab((n, url) => ({href: url, visible: true, data: null, unavailable: true})));
r = await visit({kind: 'verify', target: T, phase: 'main'}, d);
assert.equal(r.status, 'skip'); assert.deepEqual(d.sent[0].data, {schema: 'bet365-unavailable-v1', event_id: '123'});
// prednosť overenia preruší bežný detail, nie overenie
d = deps(fakeTab((n, url) => ({href: url, visible: true, data: null})), {preempt: () => true});
assert.equal((await visit({kind: 'detail', target: T, phase: 'main'}, d)).status, 'preempted');
// zoznam: odošle sa raz, keď sa počet riadkov ustáli
const rowsOf = k => Array.from({length: k}, (_, i) => ({home: 'H' + i, away: 'A' + i}));
d = deps(fakeTab((n, url) => ({href: url, visible: true, list: {schema: 'bet365-list-v1', list: 'J99', rows: rowsOf(Math.min(8, 2 + n))}, prev: []})));
r = await visit({kind: 'list', target: 'J99'}, d);
assert.equal(r.status, 'done'); assert.equal(r.rows, 8); assert.equal(d.sent.length, 1); assert.equal(d.sent[0].data.rows.length, 8);
// zoznam pod inou adresou (predošlý zoznam) -> nič
d = deps(fakeTab((n, url) => ({href: listRoute('J1', 2002), visible: true, list: {list: 'J1', rows: rowsOf(5)}, prev: []})));
assert.equal((await visit({kind: 'list', target: 'J99'}, d)).status, 'fail'); assert.equal(d.sent.length, 0);
// ázijský handicap: jedna stránka, potom klik na záložku „Asian Lines“ (adresa záložky je pri každom zápase iná)
const asked = [];
let ft = fakeTab((n, url, expr) => { asked.push(/"clickAsian":true/.test(expr)); return {href: url, visible: true, data: n < 1 ? null : mk('123', /I9\/$/.test(url) ? ['ah_-1.5'] : ['h2h']), prev: []}; });
d = deps(ft);
r = await visit({kind: 'detail', target: {...T, markets: ['h2h', 'ah_-1.5']}, phase: 'main'}, d);
assert.equal(r.status, 'done'); assert.equal(ft.urls.length, 1, 'len jedno načítanie stránky'); assert.equal(ft.tabbed, 1);
assert.ok(asked.includes(true)); assert.ok(!r.noAsian); assert.equal(d.sent.length, 2); assert.ok(d.sent[1].url.endsWith('I9/'));
assert.ok(d.clock < 5, 'hlavné trhy + ázijský handicap do 5 s');
// zápas bez záložky Asian Lines -> hotovo s príznakom noAsian
ft = fakeTab((n, url) => ({href: url, visible: true, data: mk('123', ['h2h']), prev: []})); ft.noTab = true;
r = await visit({kind: 'detail', target: {...T, markets: ['h2h', 'ah_-1.5']}, phase: 'main'}, deps(ft));
assert.equal(r.status, 'done'); assert.equal(r.noAsian, true);
// alt_ah vypnuté: hlavný trh je vykreslený, čiara nekončí na .5 -> hotovo skôr než za 3 s; s čiarou na .5 sa číta normálne
ft = fakeTab((n, url) => ({href: url, visible: true, data: mk('123', ['h2h']), prev: [], ahCells: /I9\/$/.test(url) ? 2 : 0}));
d = deps(ft, {altAh: false});
r = await visit({kind: 'detail', target: {...T, markets: ['h2h', 'ah_-1.5']}, phase: 'main'}, d);
assert.equal(r.status, 'done'); assert.equal(r.noAsian, true); assert.equal(r.early, true); assert.ok(d.clock < 4.5, 'bez čakania 3 s na záložke: ' + d.clock);
ft = fakeTab((n, url) => ({href: url, visible: true, data: mk('123', /I9\/$/.test(url) ? ['ah_-1.5'] : ['h2h']), prev: [], ahCells: /I9\/$/.test(url) ? 2 : 0}));
r = await visit({kind: 'detail', target: {...T, markets: ['h2h', 'ah_-1.5']}, phase: 'main'}, deps(ft, {altAh: false}));
assert.ok(!r.noAsian && r.t.ah != null, 'čiara na .5 sa pri vypnutom alt_ah stále prečíta');
// vypnutý ázijský handicap (nedávno na Bet365 nebol) -> záložka sa neskúša
ft = fakeTab((n, url) => ({href: url, visible: true, data: mk('123', ['h2h']), prev: []}));
r = await visit({kind: 'detail', target: {...T, markets: ['h2h', 'ah_-1.5']}, phase: 'main'}, deps(ft, {asianOff: () => true}));
assert.equal(ft.tabbed, 0); assert.ok(!r.noAsian);

// --- slučka: hlavné trhy + ázijský handicap, potom blokácia zastaví všetko
{
  let clock = 2000, stopped = '';
  const p2 = {at: 2000, bet365: {enabled: true, version: 2, lists: [], targets: [{...T, event_id: '5', start: 9000, markets: ['h2h', 'ah_-1.5']}, {...T, event_id: '6', start: 9000}]}};
  const tab = fakeTab((n, url) => /E6\//.test(url) ? {href: url, visible: true, blocked: true}
    : {href: url, visible: true, data: mk('5', /I9\/$/.test(url) ? ['ah_-1.5'] : ['h2h']), prev: []});
  const stats = {done: 0, skipped: 0, verifies: 0, lists_done: 0, lanes: {}};
  const sent = [];
  const res = await runLane({name: 'fast', planner: new Planner(() => p2, () => clock), plan: () => ({...p2, at: clock}), tab, domSrc: () => '', now: () => clock,
    sleep: async ms => { clock += ms / 1000; }, upload: async it => { sent.push(it); }, stats, minGap: 4, stopped: () => !!stopped, stopAll: x => { stopped = x; }});
  assert.equal(res, 'blocked'); assert.ok(stopped.includes('blokuje'));
  assert.deepEqual(tab.urls.map(u => u.slice(-10)), ['/E5/F3/I1/', '/E6/F3/I1/']);
  assert.equal(stats.done, 1); assert.equal(sent.length, 2);
}

// --- pamäť: upratanie po každých gcEvery návštevách, výmena karty za novú po recycleSec
{
  let clock = 3000, gcs = 0, swaps = 0;
  const p3 = {at: 3000, bet365: {enabled: true, version: 2, lists: [], targets: ['11', '12', '13', '14', '15', '16'].map(id => ({...T, event_id: id, start: 99000}))}};
  const page = (n, url) => ({href: url, visible: true, data: mk(/E(\d+)\//.exec(url)[1], ['h2h']), prev: []});
  const t1 = fakeTab(page), t2 = fakeTab(page); t1.gc = t2.gc = async () => { gcs++; };
  const d3 = {name: 'detail4', planner: new Planner(() => p3, () => clock), plan: () => ({...p3, at: clock}), tab: t1, domSrc: () => '', now: () => clock,
    sleep: async ms => { clock += ms / 1000; }, upload: async () => {}, stats: {done: 0, skipped: 0, verifies: 0, lists_done: 0, lanes: {}}, minGap: 4,
    stopped: () => clock > 3040, stopAll: () => {}, gcEvery: 2, recycleSec: 15, recycle: async () => { swaps++; return t2; }};
  assert.equal(await runLane(d3), 'stopped');
  assert.ok(gcs >= 1, 'pamäť sa upratuje'); assert.ok(swaps >= 1, 'karta sa vymenila'); assert.equal(d3.tab, t2);
  assert.ok(t1.urls.length >= 2 && t2.urls.length >= 1, 'po výmene sa číta v novej karte');
  // bez nastavenia (staré volanie) sa nič neupratuje ani nemení
  clock = 5000; gcs = 0; const t3 = fakeTab(page); t3.gc = async () => { gcs++; };
  const p4 = {...p3, at: 5000};
  await runLane({...d3, planner: new Planner(() => p4, () => clock), plan: () => ({...p4, at: clock}), tab: t3, stopped: () => clock > 5030, gcEvery: undefined, recycleSec: undefined, recycle: undefined});
  assert.equal(gcs, 0);
}

// --- výraz pre stránku: beží nad tou istou čítačkou ako rozšírenie
{
  const src = fs.readFileSync(new URL('../../extension/bet365-dom.js', import.meta.url), 'utf8');
  const sample = JSON.parse(fs.readFileSync(new URL('../../surebet/fixtures/bet365-dom-football.json', import.meta.url)));
  const node = (text = '', one = {}, many = {}) => ({textContent: text, querySelector: s => one[s] || null, querySelectorAll: s => many[s] || [], matches: () => false});
  const tx = s => node(s), dd = sample.data, vals = dd.markets[0].outcomes;
  const cells = [dd.home, 'Remíza', dd.away].map((n, i) => node('', {'.rgl-c1e976': tx(n), '.rgl-4a5de5': tx(String([vals.home, vals.draw, vals.away][i]))}));
  const h2h = node('', {'.rrb-e638': tx('Konečný výsledok')}, {'.rrb-b0': cells});
  const main = node('x', {'.mrb-713450': tx(dd.home + ' v ' + dd.away), '.mrb-383c54': tx(dd.date_label)}, {'.rrb-48': [h2h]});
  const document = {querySelector: s => s === '[role="main"]' ? main : null, querySelectorAll: () => [], visibilityState: 'visible', body: {textContent: ''}, defaultView: {navigator: {onLine: true}}};
  const out = JSON.parse(vm.runInNewContext(readExpression(src, {now: 1000, prev: [], clickAsian: true}), {document, location: {href: sample.url}, URL}));
  assert.equal(out.data.event_id, dd.event_id); assert.equal(out.data.markets[0].key, 'h2h'); assert.equal(out.href, sample.url);
  assert.ok(out.prev.length >= 1); assert.equal(out.blocked, false);
  const again = JSON.parse(vm.runInNewContext(readExpression(src, {now: 1050, prev: out.prev}), {document, location: {href: sample.url}, URL}));
  assert.equal(again.data.markets[0].observed_at, 1000, 'rovnaká cena si drží čas prvého videnia');
  const blocked = {...document, querySelector: () => null, body: {textContent: 'Access Denied'}};
  assert.equal(JSON.parse(vm.runInNewContext(readExpression(src, {now: 1, prev: []}), {document: blocked, location: {href: sample.url}, URL})).blocked, true);
}
console.log('bet365-cdp: všetky testy prešli ✅');
