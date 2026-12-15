// Test logiky samostatného automatu bez siete a bez Chrome: node tools/bet365-cdp/test.mjs
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {Planner, StandalonePlanner, STANDALONE_MARKETS, visit, runLane, readExpression, detailRoute, listRoute, listKey, listMarketOf, matchesRoute, freshPlan, safeTarget, bet365Origin} from './core.mjs';

// --- origin automatu: len https Bet365 hosty, bez cesty
assert.equal(bet365Origin(''), 'https://www.365365104.com/#');
assert.equal(bet365Origin('https://www.bet365.com'), 'https://www.bet365.com/#');
for (const bad of ['http://www.bet365.com', 'https://evil.com', 'https://www.bet365.com/x', 'https://www.bet365.com/#/AC'])
  assert.throws(() => bet365Origin(bad));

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
pl = new Planner(() => plan, () => t);
const deniedV = pl.next('fast'); pl.finish(deniedV, 'denied');
assert.equal(pl.next('fast').target.event_id, '9', '`denied` (zákaz počas behu) nie je vybavené overenie – po povolení zberu sa skúsi znova');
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

// --- zákaz z plánu/miestny zákaz počas návštevy = 'denied' (nie 'blocked'): bráne sa nič nehlási,
// karta len čaká na povolenie (skutočná blokácia stránky musí ostať 'blocked' – inak by sa bráne neohlásila).
{
  const d = deps(fakeTab((n, url) => ({href: url, visible: true, data: mk('123', ['h2h']), prev: []})), {denied: () => true});
  assert.equal((await visit({kind: 'detail', target: T, phase: 'main'}, d)).status, 'denied');
  // zákaz prišiel počas čítania stránky: stránka sama blokuje -> aj tak sa ohlási (`blocked`), nie ticho 'denied'
  let once = false;
  const d2 = deps(fakeTab((n, url) => { once = true; return {href: url, visible: true, blocked: true}; }), {denied: () => once});
  assert.equal((await visit({kind: 'detail', target: T, phase: 'main'}, d2)).status, 'blocked');
}
{
  let clock = 2500, stopped = '';
  const p = {at: 2500, bet365: {enabled: true, version: 2, lists: [], targets: [{...T, event_id: '7', start: 9000, markets: ['h2h']}]}};
  const tab = fakeTab((n, url) => ({href: url, visible: true, data: mk('7', ['h2h']), prev: []}));
  const res = await runLane({name: 'fast', planner: new Planner(() => p, () => clock), plan: () => ({...p, at: clock}), tab, domSrc: () => '', now: () => clock,
    sleep: async ms => { clock += ms / 1000; }, upload: async () => {}, stats: {done: 0, skipped: 0, verifies: 0, lists_done: 0, lanes: {}}, minGap: 4,
    stopped: () => !!stopped, stopAll: x => { stopped = x; }, denied: () => true});
  assert.equal(res, 'stopped');
  assert.equal(stopped, '', 'zákaz z plánu sa nehlási ako blokácia stránky');
  assert.equal(tab.urls.length, 0, 'zakázaná karta sa ani neotvorí');
}
// zákaz, ktorý príde počas čakania (`await d.sleep`), musí zastaviť čítanie stránky: `evaluate` vie kliknúť na
// záložku trhu a rozbaliť zavretý trh, teda urobiť požiadavku stávkovej kancelárii.
{
  for (const job of [{kind: 'detail', target: T, phase: 'main'}, {kind: 'list', target: 'J99'}]) {
    let denied = false, evals = 0;
    const tab = {closed: false, urls: [], async navigate(u) { this.urls.push(u); },
      async evaluate() { evals++; return JSON.stringify({href: '', visible: true, data: mk('123', ['h2h']), prev: []}); }};
    const d = deps(tab, {sleep: async ms => { d.clock += ms / 1000; denied = true; }, denied: () => denied});
    assert.equal((await visit(job, d)).status, 'denied', 'zákaz počas čakania (' + job.kind + ')');
    assert.equal(evals, 0, 'zákaz počas čakania: stránka sa už nečíta (' + job.kind + ')');
    assert.equal(d.sent.length, 0, 'nič sa neposiela (' + job.kind + ')');
  }
}
// zákaz, ktorý príde počas `navigate` (prázdna stránka + pauza), musí zastaviť cieľovú adresu – karta kancelárie sa neotvorí
{
  let denied = false, evals = 0;
  const tab = {closed: false, urls: [], async navigate(u, stop) { denied = true; if (stop && stop()) return false; this.urls.push(u); return true; },
    async evaluate() { evals++; return JSON.stringify({href: '', visible: true, prev: []}); }};
  const d = deps(tab, {denied: () => denied});
  assert.equal((await visit({kind: 'detail', target: T, phase: 'main'}, d)).status, 'denied');
  assert.deepEqual(tab.urls, [], 'cieľová adresa sa po zákaze neotvorí');
  assert.equal(evals, 0);
}
// zákaz počas odoslania prvého trhu zoznamu (`await flush`) – ďalšia záložka trhu sa už nepreklikne
{
  let denied = false, clicks = 0;
  const job = {kind: 'list', target: 'J99', markets: ['totals']};
  const tab = fakeTab((n, url) => ({href: url, visible: true, prev: [], list: {schema: 'bet365-list-v1', list: listKey(url), rows: [{home: 'A', away: 'B', league: 'L'}]}}));
  tab.onClick = () => { clicks++; return 'clicked'; };
  const d = deps(tab, {denied: () => denied, upload: async it => { d.sent.push(it); denied = true; }});
  assert.equal((await visit(job, d)).status, 'denied');
  assert.equal(d.sent.length, 1, '1/X/2 sa odoslal');
  assert.equal(clicks, 0, 'po zákaze žiadny klik na záložku trhu');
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

// --- nezávislý režim: katalóg líg -> stránky líg -> detaily; server netreba
{
  let clock = 10000;
  const noPlan = {at: 0};
  const P = new StandalonePlanner(() => noPlan, () => clock, {regions: []});
  // prvé je načítanie katalógu (len karta so zoznamami), iné karty zatiaľ nemajú čo robiť
  assert.equal(P.next('fast'), null);
  let j = P.next('lists'); assert.equal(j.kind, 'catalog'); assert.equal(P.next('detail3'), null, 'katalóg nečítajú dve karty naraz');
  // neúplný katalóg sa neprijme, úplný áno; Esoccer sa vynechá
  assert.equal(P.setCatalog([['Európa', 'Liga 1', '101']]), false);
  const cat = Array.from({length: 24}, (_, i) => ['Európa', 'Liga ' + i, String(200 + i)]).concat([['Esoccer', 'Esoccer Battle', '999'], ['Amerika', 'zlé číslo', 'x1']]);
  assert.equal(P.setCatalog(cat), true); P.finish(j, 'done', {});
  assert.equal(P.leagues.size, 24); assert.ok(!P.leagues.has('E999'));
  // nové ligy idú na rad, dve karty si nevezmú tú istú
  const a = P.next('lists'), b = P.next('detail3');
  assert.equal(a.kind, 'list'); assert.equal(b.kind, 'list'); assert.notEqual(a.target, b.target); assert.deepEqual(a.markets, [], 'nová liga: najprv len 1/X/2');
  // liga so zápasmi: zápasy z pamäte stránky (číslo, mená, začiatok UTC) -> detaily; liga bez zápasov -> prázdna
  const bc = t => new Date(t * 1000).toISOString().replace(/[-:T]/g, '').slice(0, 14);
  P.observeList(a.target, {rows: [{league: 'Liga 0'}, {league: 'Liga 0'}]}, {key: '#AC#B1#C1#D1002#' + a.target + '#G40#', rows: [['5001', 'A', 'B', bc(clock + 3600), 'x'], ['5002', 'C', 'D', bc(clock + 30 * 3600), 'x'], ['zle', 'E', 'F', bc(clock + 60), 'x'], ['5003', 'G', 'H', bc(clock + 100 * 3600), 'x']]});
  P.finish(a, 'done', {}); P.finish(b, 'skip', {reason: 'zoznam nie je dostupný'});
  const la = P.leagues.get(a.target), lb = P.leagues.get(b.target);
  assert.equal(la.state, 'ok'); assert.equal(la.next, clock + 3600); assert.equal(lb.state, 'empty'); assert.equal(P.fixtures.size, 3);
  assert.equal(P.total(), 2, 'detaily len do 48 h');
  // karta na detaily berie najbližší nový zápas; zápas za 100 h nikdy
  let d1 = P.next('fast'); assert.equal(d1.kind, 'detail'); assert.equal(d1.target.event_id, '5001'); assert.deepEqual(d1.target.markets, STANDALONE_MARKETS);
  let d2 = P.next('fast'); assert.equal(d2.target.event_id, '5002'); P.finish(d1, 'done', {}); P.finish(d2, 'done', {});
  // prečítaj zvyšné nové ligy ako prázdne
  for (;;) { const x = P.next('lists'); if (!x || x.kind !== 'list') break; P.finish(x, 'skip', {reason: 'zoznam nie je dostupný'}); }
  assert.equal(P.stats().fresh, 0); assert.equal(P.next('lists'), null, 'všetko čerstvé -> nič na práci');
  // po 3 min je horúca liga (zápas do 3 h) znova na rade, prázdne ligy až po 90 min; zápas do 3 h po 3 min, vzdialenejší neskôr
  clock += 200;
  j = P.next('lists'); assert.equal(j.kind, 'list'); assert.equal(j.target, a.target); assert.deepEqual(j.markets, ['totals', 'btts', 'dc'], 'liga so zápasom do 72 h: aj ďalšie trhy');
  // trh, ktorý liga práve nemá (v odpovedi chýba), sa hodinu neskúša
  P.finish(j, 'done', {extra: {h2h: 2, totals: 2}}); clock += 200;
  j = P.next('lists'); assert.equal(j.target, a.target); assert.deepEqual(j.markets, ['totals']); P.finish(j, 'fail', {reason: 'stránka neodpovedá'});
  assert.equal(P.next('lists').target.event_id, '5001', 'liga po zlyhaní 5 min čaká, karta zatiaľ číta detail zápasu do 3 h (na rade po 5 min)');
  clock += 5400;
  const kinds = []; for (let i = 0; i < 30; i++) { const x = P.next('detail3'); if (!x) break; kinds.push(x.kind); P.finish(x, x.kind === 'list' ? 'skip' : 'done', {reason: 'zoznam nie je dostupný'}); }
  assert.ok(kinds.includes('catalog') && kinds.filter(k => k === 'list').length === 24, 'po 90 min katalóg aj všetky ligy znova: ' + kinds.join(','));
  // nedostupný zápas sa načas neskúša; uloženie a obnova stavu
  const Q = new StandalonePlanner(() => noPlan, () => clock, {regions: []}); Q.load(JSON.parse(JSON.stringify(P.dump())));
  assert.equal(Q.leagues.size, 24); assert.equal(Q.catalogAt, P.catalogAt);
  // overenie tipu zo servera má prednosť, keď je plán čerstvý
  const live = {at: clock, bet365: {enabled: true, version: 2, verify: [{event_id: '777', start: clock + 900, markets: ['h2h'], verify_at: clock - 1}]}};
  const R = new StandalonePlanner(() => live, () => clock, {regions: []}); assert.equal(R.next('fast').kind, 'verify');
  // čerstvý plán servera: jeho „horúce“ zápasy (aj tenis) a tenisové zoznamy sa čítajú ďalej; prehľady oblastí (J) nie
  const hot = {at: clock, bet365: {enabled: true, version: 2, lists: ['T55', 'J1'], targets: [{event_id: '888', start: clock + 5000, markets: ['h2h'], priority: 0, sport: 'tennis'}]}};
  const R2 = new StandalonePlanner(() => hot, () => clock, {regions: [], serverTargets: true}); R2.catalogAt = clock;
  const R3 = new StandalonePlanner(() => hot, () => clock, {regions: []}); R3.catalogAt = clock; assert.equal(R3.next('lists'), null, 'bez server_targets sa zoznamy ani zápasy servera neberú'); assert.equal(R3.next('fast'), null);
  const t55 = R2.next('lists'); assert.equal(t55.kind, 'list'); assert.equal(t55.target, 'T55'); assert.deepEqual(t55.markets, []);
  const h888 = R2.next('fast'); assert.equal(h888.kind, 'detail'); assert.equal(h888.target.sport, 'tennis');
  R2.finish(t55, 'done', {}); R2.finish(h888, 'done', {}); assert.equal(R2.next('lists'), null); assert.equal(R2.next('fast'), null);
  clock += 130; assert.equal(R2.next('fast'), null, 'starý plán servera (130 s) sa už neberie');
  hot.at = clock; assert.equal(R2.next('fast').target.event_id, '888', 'zápas s prioritou 0 znova po 2 min'); clock -= 130;
  // návšteva katalógu a ligy s atrapou karty: plánovač dostane ligy aj zápasy, zoznam sa odošle
  clock = 20000;
  const S = new StandalonePlanner(() => noPlan, () => clock, {regions: []});
  const catTab = fakeTab((n, url) => ({href: url, visible: true, data: null, catalog: n < 2 ? [] : cat}));
  const stats = {done: 0, skipped: 0, verifies: 0, lists_done: 0, lanes: {}}, sent = [], logs = [];
  let tabNow = catTab;
  const lane = {name: 'lists', planner: S, plan: () => noPlan, get tab() { return tabNow; }, set tab(v) { tabNow = v; }, domSrc: () => '', now: () => clock, sleep: async ms => { clock += ms / 1000; },
    upload: async it => { sent.push(it); }, stats, minGap: 4, standalone: true, log: e => logs.push(e), stopped: () => logs.length >= 2, stopAll: () => {}};
  const listTab = fakeTab((n, url) => ({href: url, visible: true, prev: [], list: {schema: 'bet365-list-v1', list: listKey(url), rows: [{home: 'A', away: 'B', league: 'L'}]},
    mem: {key: '#AC#B1#C1#D1002#' + listKey(url) + '#G40#', rows: [['6001', 'A', 'B', bc(clock + 7200), 'L']]}}));
  const origNext = S.next.bind(S); S.next = l => { const x = origNext(l); if (x && x.kind === 'list') tabNow = listTab; return x; };
  assert.equal(await runLane(lane), 'stopped');
  assert.deepEqual(logs.map(e => e.kind + ':' + e.status), ['catalog:done', 'list:done']);
  assert.equal(S.leagues.size, 24); assert.equal(S.fixtures.get('6001').home, 'A'); assert.equal(sent.length, 1); assert.equal(sent[0].data.list, logs[1].id);
  // --- tenis: vlastný katalóg turnajov, stránky turnajov (len víťaz zápasu), žiadne detaily
  {
    const TN = new StandalonePlanner(() => noPlan, () => clock, {regions: [], sports: ['soccer', 'tennis']}); TN.catalogAt = clock;
    const c = TN.next('lists'); assert.equal(c.kind, 'catalog'); assert.equal(c.sport, 'tennis'); assert.equal(c.target, 'catalog:tennis'); assert.ok(c.url.endsWith('/AS/B13/K^5/'));
    assert.equal(TN.setCatalog(Array.from({length: 6}, (_, i) => ['ATP Tour', 'Turnaj ' + i, String(300 + i)]).concat([['Virtuálny tenis', 'Rockville', '399']]), 'tennis'), true); TN.finish(c, 'done', {});
    assert.equal(TN.leagues.size, 6); const t1 = TN.next('lists'); assert.equal(t1.target, 'T300'); assert.deepEqual(t1.markets, []);
    TN.observeList('T300', {rows: [{league: 'Turnaj 0'}]}, {rows: [['9001', 'A', 'B', bc(clock + 1800), '']]}); TN.finish(t1, 'done', {extra: {h2h: 1}});
    assert.equal(TN.leagues.get('T300').state, 'ok'); assert.equal(TN.fixtures.size, 0, 'tenis nejde do detailov'); assert.equal(TN.every(TN.leagues.get('T300'), clock), 90);
    const TN2 = new StandalonePlanner(() => noPlan, () => clock, {regions: [], sports: ['soccer', 'tennis']}); TN2.load(JSON.parse(JSON.stringify(TN.dump())));
    assert.equal(TN2.leagues.get('T300').state, 'ok'); assert.equal(TN2.cat.get('tennis').at, TN.cat.get('tennis').at);
    // starší uložený stav (len čísla futbalových líg) sa načíta
    const OLD = new StandalonePlanner(() => noPlan, () => clock, {regions: []}); OLD.load({v: 1, catalogAt: 5, leagues: [{id: '123', name: 'x', state: 'ok', next: 9, visited: 8, n: 2}], fixtures: []});
    assert.equal(OLD.leagues.get('E123').n, 2); assert.equal(OLD.catalogAt, 5);
  }
  // --- prehľady oblastí: „najbližších 12 hodín“ a bežné zobrazenie, zlúčené odoslanie, zápasy z pamäte idú do detailov
  {
    const G = new StandalonePlanner(() => noPlan, () => clock, {regions: ['12']}); G.catalogAt = clock;
    const g1 = G.next('lists'); assert.equal(g1.target, 'J12'); assert.equal(g1.view, 'near'); assert.ok(g1.url.endsWith('/G40/J12/I1/Q1/F^2002/')); assert.deepEqual(g1.markets, ['totals', 'btts', 'dc']);
    assert.equal(G.next('detail3'), null, 'druhé zobrazenie tej istej oblasti nejde súbežne');
    const rowsNear = [{g: 0, home: 'A', away: 'B', date_label: '', time_label: 'Str 20:00', outcomes: {home: 2, draw: 3, away: 4}, observed_at: clock}];
    assert.equal(G.mergeList(g1, 'h2h', {schema: 'bet365-list-v1', list: 'J12', rows: rowsNear}, clock).rows.length, 1);
    G.observeList('J12', {rows: rowsNear}, {key: '#AC#B1#C1#D1002#G40#J12#I1#Q1#F^2002#', rows: [['7001', 'A', 'B', bc(clock + 3600), 'Liga']]});
    G.finish(g1, 'done', {extra: {h2h: 1, totals: 1}});
    assert.equal(G.fixtures.get('7001').home, 'A'); assert.equal(G.leagues.size, 0, 'prehľad oblasti ligy nezakladá');
    const g2 = G.next('lists'); assert.equal(g2.view, 'mid'); assert.ok(g2.url.endsWith('/G40/J12/Q1/F^2002/')); assert.deepEqual(g2.markets, []);
    clock += 100;
    const rowsMid = [{g: 0, home: 'C', away: 'D', date_label: '', time_label: 'Št 18:00', outcomes: {home: 2, draw: 3, away: 4}, observed_at: clock}];
    assert.deepEqual(G.mergeList(g2, 'h2h', {schema: 'bet365-list-v1', list: 'J12', rows: rowsMid}, clock).rows.map(r => r.home + r.g), ['C0', 'A200'], 'zlúčené: vlastné riadky + čerstvé riadky druhého zobrazenia');
    G.finish(g2, 'done', {extra: {h2h: 1}});
    clock += 250;
    assert.equal(G.mergeList(g2, 'h2h', {list: 'J12', rows: rowsMid.map(r => ({...r, observed_at: clock}))}, clock).rows.length, 1, 'riadky druhého zobrazenia staršie ako 300 s sa neodošlú');
    const g3 = G.next('lists'); assert.equal(g3.view, 'near'); assert.deepEqual(g3.markets, ['totals'], 'trh, ktorý v prehľade chýbal, sa hodinu neskúša');
    // čo Bet365 nemá, prežije reštart programu
    G.miss(G.gone, '7001'); const G2 = new StandalonePlanner(() => noPlan, () => clock, {regions: []}); G2.load(JSON.parse(JSON.stringify(G.dump()))); assert.ok(G2.off(G2.gone, '7001'));
    clock -= 350;
  }
  // liga, kde sa hrá len naživo: stránka je načítaná (pamäť), riadok žiadny -> bez čakania 30 s, plánovač dostane zápasy z pamäte
  {
    const liveOnly = fakeTab((n, url) => ({href: url, visible: true, prev: [], list: {list: listKey(url), rows: []}, mem: {key: '#AC#B1#C1#D1002#' + listKey(url) + '#G40#', rows: [['8001', 'A', 'B', bc(clock - 600), 'L']]}}));
    const got = []; const dl = deps(liveOnly, {onList: (id, list, mem) => got.push([id, list, mem.rows.length])});
    const rl = await visit({kind: 'list', target: 'E300'}, dl);
    assert.equal(rl.status, 'skip'); assert.ok(/čitateľné/.test(rl.reason)); assert.ok(dl.clock < 12, 'bez čakania 30 s: ' + dl.clock); assert.deepEqual(got, [['E300', null, 1]]);
    const H = new StandalonePlanner(() => noPlan, () => clock, {regions: []}); H.observeList('E300', null, {rows: [['8001', 'A', 'B', bc(clock - 600), 'L']]});
    assert.equal(H.leagues.get('E300').state, 'ok'); assert.equal(H.every(H.leagues.get('E300'), clock), 3600, 'liga len so zápasmi naživo sa číta zriedka');
  }
  // oklieštený obsah Bet365 (anglický, bez menších líg): „zápas nie je k dispozícii“ sa serveru nehlási a skúsi sa o 5 min
  {
    const D = new StandalonePlanner(() => noPlan, () => clock, {regions: []});
    assert.equal(D.degraded(), false); D.note({foreign: true}); assert.equal(D.degraded(), true); assert.equal(D.stats().content, 'oklieštený');
    const goneTab = fakeTab((n, url) => ({href: url, visible: true, prev: [], unavailable: true}));
    const tgt = {event_id: '9001', sport: 'soccer', home: 'A', away: 'B', start: clock + 3600, markets: ['h2h']};
    const dg = deps(goneTab, {degraded: () => D.degraded()}); const rg = await visit({kind: 'detail', target: tgt, phase: 'main'}, dg);
    assert.equal(rg.status, 'skip'); assert.equal(rg.soft, true); assert.ok(!rg.gone); assert.equal(dg.sent.length, 0, 'serveru sa „nedostupný“ neposiela');
    D.defer('9001', 300); assert.ok(D.off(D.gone, '9001')); clock += 301; assert.ok(!D.off(D.gone, '9001')); clock -= 301;
    // plný obsah: zápas sa hlási ako doteraz; návrat plného obsahu zmaže zápisy „nie je“
    const dn = deps(goneTab, {degraded: () => false}); const rn = await visit({kind: 'detail', target: tgt, phase: 'main'}, dn);
    assert.equal(rn.gone, true); assert.equal(dn.sent[0].data.schema, 'bet365-unavailable-v1');
    D.miss(D.noAsian, '9002'); D.note({native: true}); assert.equal(D.degraded(), true, 'jedna stránka v jazyku účtu stav nemení');
    for (let i = 0; i < 3; i++) D.note({native: true}); assert.equal(D.degraded(), false); assert.equal(D.noAsian.size, 0); assert.equal(D.gone.size, 0); assert.equal(D.stats().content, 'plný');
    // liga so zápasmi v oklieštenom obsahu „nedostupná“ -> ostáva, skúsi sa o 5 min
    D.note({foreign: true}); D.setCatalog(Array.from({length: 24}, (_, i) => ['R', 'Liga ' + i, String(500 + i)]));
    D.observeList('E500', {rows: [{home: 'A', away: 'B'}]}, {rows: [['9101', 'A', 'B', bc(clock + 7200), 'L']]});
    D.inflight.add('E500'); D.finish({kind: 'list', target: 'E500'}, 'skip', {reason: 'zoznam nie je dostupný'});
    assert.equal(D.leagues.get('E500').state, 'ok'); assert.ok(D.leagues.get('E500').hold > clock);
    // staršie uložené zápisy „nie je“ (bez značky mode) sa nenačítajú
    const O = new StandalonePlanner(() => noPlan, () => clock, {regions: []}); O.load({v: 1, leagues: [], fixtures: [], gone: [['7', {n: 1, until: clock + 999}]], noAsian: [['8', {n: 1, until: clock + 999}]]});
    assert.equal(O.gone.size + O.noAsian.size, 0);
  }
  // nápoveď servera určuje len tempo detailov: zápas bez inej stávkovky raz za hodinu, blízko surebetu častejšie
  {
    let hp = {at: clock, bet365: {enabled: true, version: 2, targets: [{event_id: '9501', start: clock + 7200, markets: ['h2h'], priority: 2}, {event_id: '9502', start: clock + 7200, markets: ['h2h'], priority: 0}]}};
    const HN = new StandalonePlanner(() => hp, () => clock, {regions: [], sports: []});
    for (const id of ['9501', '9502', '9503']) HN.fixtures.set(id, {event_id: id, home: 'A' + id, away: 'B', start: clock + 7200, comp: '', seen: clock, first: clock});
    const seen = []; for (let i = 0; i < 3; i++) { const j = HN.next('fast'); seen.push(j.target.event_id); HN.finish(j, 'done', {}); }
    assert.deepEqual(seen.sort(), ['9501', '9502', '9503'], 'prvá návšteva ide pre všetky (zberač si zápasy hľadá sám)');
    clock += 200; hp = {...hp, at: clock};
    const a = HN.next('fast'); assert.equal(a.target.event_id, '9502', 'blízko surebetu: po 180 s znova'); HN.finish(a, 'done', {});
    assert.equal(HN.next('fast'), null, 'ostatné ešte nie sú na rade');
    clock += 150; hp = {...hp, at: clock};
    const b = HN.next('fast'); assert.equal(b.target.event_id, '9503', 'bez nápovede bežné tempo (300 s)'); HN.finish(b, 'done', {});
    clock += 700; hp = {...hp, at: clock};
    const ids = []; for (let j; (j = HN.next('fast'));) { ids.push(j.target.event_id); HN.finish(j, 'done', {}); }
    assert.ok(!ids.includes('9501'), 'zápas, ktorý nemá iná stávkovka, sa hodinu nečíta');
    const NH = new StandalonePlanner(() => hp, () => clock, {regions: [], sports: [], hints: false});
    NH.fixtures.set('9501', {event_id: '9501', home: 'A', away: 'B', start: clock + 7200, comp: '', seen: clock, first: clock}); NH.visited.set('9501', clock - 400);
    assert.equal(NH.next('fast').target.event_id, '9501', 'vypnutá nápoveď = bežné tempo');
    clock -= 1050;
  }
  // nápoveď servera k zoznamom: blízko surebetu častejšie, zoznam bez inej stávkovky raz za hodinu
  {
    const lp = {at: clock, bet365: {enabled: true, version: 2, list_hints: {T901: {paired: 3, hot: 1, alone: 0}, T902: {paired: 0, hot: 0, alone: 4}, T903: {paired: 2, hot: 0, alone: 1}, 'x': {paired: 1, hot: 0, alone: 0}}}};
    const LH = new StandalonePlanner(() => lp, () => clock, {regions: [], sports: []});
    for (const id of ['T901', 'T902', 'T903', 'T904']) LH.leagues.set(id, {lid: id, name: id, region: '', state: 'ok', next: clock + 3600, visited: clock, n: 3, hold: 0});
    assert.equal(LH.next('lists'), null); assert.equal(LH.listHint.size, 3, 'neplatný kľúč sa neberie');
    const ev = id => LH.every(LH.leagues.get(id), clock);
    assert.deepEqual([ev('T901'), ev('T902'), ev('T903'), ev('T904')], [75, 21600, 150, 150]);
    assert.deepEqual(LH.stats().list_hints, {hot: 1, paired: 1, alone: 1, unknown: 1});
    const NL = new StandalonePlanner(() => lp, () => clock, {regions: [], sports: [], hints: false});
    NL.leagues.set('T902', {lid: 'T902', name: '', region: '', state: 'ok', next: clock + 3600, visited: clock, n: 3, hold: 0}); NL.next('lists');
    assert.equal(NL.every(NL.leagues.get('T902'), clock), 150, 'vypnutá nápoveď = bežné tempo');
  }
  // hokej a volejbal: katalóg nesie adresu stránky súťaže, zoznam sa číta z nej, detaily zápasov sa neplánujú
  {
    const HK = new StandalonePlanner(() => noPlan, () => clock, {regions: [], sports: ['hockey', 'volleyball']});
    assert.equal(listKey('https://www.365365104.com/#/AC/B17/C20836572/D48/E972/F10/'), 'H20836572');
    assert.equal(listKey('https://www.365365104.com/#/AC/B91/C21181679/D48/E910000/F4/'), 'V21181679');
    assert.equal(listMarketOf('https://www.365365104.com/#/AC/B17/C20836572/D48/E972/F10/'), 'h2h');
    const c1 = HK.next('lists'); assert.equal(c1.kind, 'catalog'); assert.equal(c1.sport, 'hockey'); assert.ok(c1.url.endsWith('/AS/B17/K^5/'));
    assert.equal(HK.setCatalog([['', 'NHL', '20836572'], ['', 'x', '1']], 'hockey'), false, 'bez adresy súťaže sa katalóg neprijme');
    assert.equal(HK.setCatalog([['', 'NHL', '20836572', '/AC/B17/C20836572/D48/E972/F10/'], ['', 'KHL', '2', '/AC/B17/C2/D48/E972/F10/'], ['', 'SHL', '3', '/AC/B17/C3/D48/E5/F10/'], ['', 'zlá', '4', '/AC/B1/C4/']], 'hockey'), true);
    HK.finish(c1, 'done');
    assert.equal(HK.leagues.size, 3); assert.equal(HK.leagues.get('H3').route, '/AC/B17/C3/D48/E5/F10/');
    const c2 = HK.next('lists'); assert.equal(c2.sport, 'volleyball'); HK.cat.get('volleyball').at = clock; HK.finish(c2, 'done');
    const j = HK.next('lists'); assert.equal(j.kind, 'list'); assert.ok(/^H\d+$/.test(j.target)); assert.ok(j.url.endsWith(HK.leagues.get(j.target).route)); assert.deepEqual(j.markets, []);
    HK.observeList(j.target, {rows: [{home: 'A', away: 'B'}, {home: 'A', away: 'B', key: 'totals_5.5'}]}, {key: '#AC#B17#C' + j.target.slice(1) + '#D48#E972#F10#', rows: [['9', 'A', 'B', bc(clock + 7200), '']]});
    HK.finish(j, 'done', {extra: {h2h: 2}});
    assert.equal(HK.leagues.get(j.target).state, 'ok'); assert.equal(HK.fixtures.size, 0, 'hokej: bez detailov zápasov'); assert.equal(HK.stats().hockey, 1);
    const HK2 = new StandalonePlanner(() => noPlan, () => clock, {regions: [], sports: ['hockey']}); HK2.load(JSON.parse(JSON.stringify(HK.dump())));
    assert.equal(HK2.leagues.get(j.target).route, HK.leagues.get(j.target).route, 'adresa súťaže prežije reštart');
  }
  // zákaz (`denied`) prerušil návštevu ligy – nie je to neúspešná návšteva, liga sa nesmie odložiť o 5 min
  {
    const SD = new StandalonePlanner(() => noPlan, () => clock, {regions: [], sports: []});
    SD.leagues.set('E700', {lid: 'E700', name: 'Liga', region: '', state: 'new', next: 0, visited: 0, n: 0, hold: 0, added: clock});
    const l = SD.next('lists');
    assert.equal(l.target, 'E700');
    SD.finish(l, 'denied');
    const again = SD.next('lists');
    assert.ok(again && again.target === 'E700', 'zákaz nie je neúspešná návšteva: liga sa neodkladá o 5 min');
  }
  // pamäť stránky menuje iný zoznam -> riadky sa neodošlú
  const wrong = fakeTab((n, url) => ({href: url, visible: true, prev: [], list: {list: 'E200', rows: [{home: 'A', away: 'B'}]}, mem: {key: '#AC#B1#C1#D1002#E999#G40#', rows: [['1', 'A', 'B', '', '']]}}));
  const dw = deps(wrong, {onList: () => {}}); const rw = await visit({kind: 'list', target: 'E200'}, dw);
  assert.equal(rw.status, 'skip'); assert.equal(dw.sent.length, 0);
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
// Regresia: null položka v bet365.list_hints pre existujúcu ligu nesmie zhodiť StandalonePlanner.next().
{
  let t = 50000;
  const sp = new StandalonePlanner(() => ({at: t, bet365: {enabled: true, version: 2, list_hints: {E100: null, E101: 'bad'}}}), () => t, {sports: ['soccer']});
  sp.catalogAt = t;
  sp.leagues.set('E100', {lid: 'E100', name: 'L', region: 'R', state: 'ok', next: t + 3600, visited: 0, n: 5, hold: 0});
  assert.doesNotThrow(() => sp.next('lists'));
}
console.log('bet365-cdp: všetky testy prešli ✅');
