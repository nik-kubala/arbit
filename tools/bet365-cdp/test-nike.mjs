// Testy zberača Niké bez siete a bez Chrome: atrapa stránky odpovedá na výrazy fetch.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import zlib from 'node:zlib';
import {NikeCollector, trimNike, listPath, detailPath, days, fetchExpression, menuSlugs, cataloguePath, PAGE_LIMIT,
  MAX_PAGES, MENUS, PRE_MAX_AGE, NIKE_ORIGIN} from './nike.mjs';

// Katalóg menu z reálneho záznamu (HAR 18. 11. 2026, vetva feat/nike-ingestion): init-data/portal má tvar
// {menu: {items: [{slug, sportId, items: [...]}, …]}}. Bez siete; slúži len na tvar, nie na kurzy.
const FIX = JSON.parse(zlib.gunzipSync(fs.readFileSync(new URL('../../surebet/bookmakers/nike/fixtures/prematch.json.gz', import.meta.url))));
const CAT = FIX.catalogue;
const catOf = slots => ({menu: {items: slots.map(([slug, sportId]) => ({slug, sportId, items: [{slug: slug + '/liga', sportId}]}))}});

function world(handler, extra = {}) {
  const w = {t: 1000, sent: [], calls: [], saved: null, plan: {at: 1000, wanted: {nike: []}, hot: {nike: []}}};
  w.d = {now: () => w.t, sleep: ms => new Promise(resolve => setImmediate(() => { w.t += ms / 1000; resolve(); })),
    upload: async item => { w.sent.push(item); }, plan: () => w.plan, say: () => {},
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
assert.ok(listPath('2026-11-11', '%2Ffutbal', '').includes(
  `date=2026-11-11&limit=${PAGE_LIMIT}&live=false&menu=%2Ffutbal&minutes&order=&prematch=true`));
assert.equal(PAGE_LIMIT, 100);            // archív nike.js:5: limit 100 prejde, >~100 = HTTP 400 (polovica strán proti 50)
assert.equal(detailPath('a b'), '/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=a%20b');
assert.ok(fetchExpression('/x').includes('nike\\.sk'));
const d0 = new Date(2026, 10, 11, 10, 0, 0).getTime();
assert.deepEqual(days(d0, 32), ['2026-11-11', '2026-11-12']); assert.equal(days(d0, 40).length, 3);

// katalóg menu: koreňové športy z init-data (reálny záznam), hlbšie vetvy a uzly bez sportId sa preskočia
const real = menuSlugs(CAT);
assert.equal(real.length, 32, 'záznam z 18. 11. 2026: 32 koreňových menu (4 pôvodné + basketbal, hádzaná, šach…)' );
assert.deepEqual(real.slice(0, 3), ['%2Ffutbal', '%2Fhokej', '%2Ftenis']);
assert.ok(real.includes('%2Fbasketbal') && real.includes('%2Fstolny-tenis') && real.includes('%2Fcounter-strike'));
assert.ok(real.every(s => /^%2F[a-z0-9-]+$/.test(s)), 'iba koreňové slugy – ligy nie sú menu');
assert.deepEqual(menuSlugs(catOf([['/futbal', 1], ['/hadzana', 11]])), ['%2Ffutbal', '%2Fhadzana']);
assert.deepEqual(menuSlugs({menu: {items: [{slug: '/promo'}, {slug: 'x', sportId: 1}, {slug: '/golf', sportId: 92}]}}), ['%2Fgolf']);
assert.deepEqual(menuSlugs({menu: 'nie-objekt'}), []);

// zoznamy: menu z katalógu stránky, značky pre bránu (pass/page/chains/end), tempo najviac 5/s
let w = world(path => /init-data\/portal/.test(path) ? catOf([['/futbal', 1], ['/hokej', 3], ['/hadzana', 11], ['/efutbal', 183]])
  : /search\/portal/.test(path) ? (/menu=%2Ffutbal/.test(path) && /order=&/.test(path) ? page(50, true, 50)
    : /menu=%2Ffutbal/.test(path) ? page(10, false, 60) : page(0, false, 0)) : 404);
let c = new NikeCollector(w.d);
await c.lists();
const nDays = days(1000 * 1000, 32).length;
const lists = w.sent.filter(x => /search\/portal/.test(x.url));
assert.deepEqual(c.menus, ['%2Ffutbal', '%2Fhokej', '%2Fhadzana', '%2Fefutbal'], 'menu objaví init-data, nie konštanta');
assert.equal(w.calls.filter(x => /init-data/.test(x.path)).length, 1);
assert.equal(lists.length, nDays * 4 + nDays, 'každý deň × 4 menu + druhá strana futbalu');
assert.equal(new Set(lists.map(x => /[?&]pass=(\d+)/.exec(x.url)[1])).size, 1, 'jedno kolo = jeden pass');
assert.ok(lists.every(x => /&chains=\d+/.test(x.url) && /&page=\d+/.test(x.url)), 'strana nesie pass/page/chains');
assert.equal(lists.filter(x => /&end=done$/.test(x.url)).length, nDays * 4, 'štyri reťazce na deň skončili na hasMoreBets=false');
assert.ok(lists.some(x => /menu=%2Ffutbal/.test(x.url) && /&page=1&/.test(x.url) && /&end=done$/.test(x.url)), 'druhá strana futbalu');
assert.ok(w.calls.every(x => !/pass=|pass_started_at|page=|chains=|end=/.test(x.path)), 'značky idú len do uploadu, nie do požiadavky');
assert.ok(w.sent.every(x => x.url.startsWith(NIKE_ORIGIN + '/api-gw/nikeone/v1/') && x.body === null && x.captured_at > 0));
assert.equal(c.stat.ends.done, nDays * 4);
const ts = w.calls.map(x => x.t).sort((a, b) => a - b);
assert.ok(ts.every((x, i) => !i || x - ts[i - 1] >= 0.199), 'začiatky požiadaviek najmenej 0,2 s od seba (5/s)');

// záložný zoznam, keď katalóg nepríde, a rotácia okien: 13 menu sa otočí za 3 kolá
w = world(path => /init-data\/portal/.test(path) ? 404 : /search\/portal/.test(path) ? page(0, false, 0) : 404);
c = new NikeCollector(w.d);
await c.lists();
assert.deepEqual(c.menus, MENUS, 'bez katalógu platí záložný zoznam (nike_menus / archívny)');
const menusOf = (from, to) => [...new Set(w.calls.slice(from, to).filter(x => /search/.test(x.path))
  .map(x => /menu=([^&]*)/.exec(x.path)[1]))];
const windowAt = start => [...new Set(Array.from({length: Math.min(5, MENUS.length)}, (_, i) => MENUS[(start + i) % MENUS.length]))];
assert.deepEqual(menusOf(0, w.calls.length), windowAt(0), 'okno = ceil(rate) = 5 menu za kolo');
for (let cyc = 1; cyc < 3; cyc++) {
  const from = w.calls.length;
  await c.lists();
  assert.deepEqual(menusOf(from, w.calls.length), windowAt(cyc * 5), `kolo ${cyc + 1}: ďalšie okno katalógu`);
}
assert.equal(w.calls.filter(x => /init-data/.test(x.path)).length, 1, 'katalóg sa obnovuje raz za 10 min, nie každé kolo');

// nike_menus z config.json prepíše záložný zoznam (bez katalógu stránky)
w = world(path => /init-data\/portal/.test(path) ? 404 : /search\/portal/.test(path) ? page(0, false, 0) : 404,
  {cfg: {nike_menus: ['/sipky', '/golf']}});
c = new NikeCollector(w.d);
await c.lists();
assert.deepEqual(c.menus, ['%2Fsipky', '%2Fgolf']);
assert.deepEqual(menusOf(0, w.calls.length), ['%2Fsipky', '%2Fgolf']);

// koniec reťazca: opakovaný kurzor / chýbajúci kurzor / strop strán / chyba = reťazec bez `end` (brána nemaže)
const cat1 = catOf([['/futbal', 1]]);
w = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path) ? page(1, true, 50) : 404);
c = new NikeCollector(w.d); await c.lists();
assert.equal(c.stat.ends.repeat, nDays, 'ten istý kurzor = koniec (nezacykliť sa)');
assert.equal(w.calls.filter(x => /search/.test(x.path)).length, 2 * nDays);
const rup = w.sent.filter(x => /search/.test(x.url));
assert.equal(rup.filter(x => /&page=0&chains=\d+$/.test(x.url)).length, nDays, 'prvá strana bez `end` – čaká sa ďalšia');
assert.equal(rup.filter(x => /&page=1&chains=\d+&end=repeat$/.test(x.url)).length, nDays);

w = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path) ? page(1, true, null) : 404);
c = new NikeCollector(w.d); await c.lists();
assert.equal(c.stat.ends['no-cursor'], nDays, 'hasMoreBets bez kurzora = koniec');

w = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path)
  ? page(1, true, Number((/order=(\d+)/.exec(path) || [0, 0])[1]) + 1) : 404);     // kurzor stále rastie
c = new NikeCollector(w.d);
for (let i = 0; i < 10 && (c.stat.ends.cap || 0) < nDays; i++) await c.lists();
assert.equal(w.calls.filter(x => /search/.test(x.path)).length, nDays * MAX_PAGES, 'strop strán na reťazec');
assert.equal(c.stat.ends.cap, nDays);
const cup = w.sent.filter(x => /search/.test(x.url));
assert.equal(cup.filter(x => /&end=cap$/.test(x.url)).length, nDays, 'posledná strana nesie `end=cap`');
assert.equal(cup.length, nDays * MAX_PAGES, 'každá strana ide do brány, posledná s dôvodom konca');

w = world(path => /init-data\/portal/.test(path) ? catOf([['/futbal', 1], ['/hokej', 3]])
  : /menu=%2Fhokej/.test(path) ? 500 : /search\/portal/.test(path) ? page(0, false, 0) : 404);
c = new NikeCollector(w.d); await c.lists();
assert.equal(c.stat.cut, nDays, 'chyba = reťazec bez `end` – brána z prechodu nemaže');
assert.equal(c.stat.ends.done, nDays);
assert.equal(w.sent.filter(x => /hokej/.test(x.url)).length, 0);

// detaily: hľadané zo servera, čerstvý sa neopakuje, horúci po 6 s, obnova v polovici platnosti
w = world(path => /extended/.test(path) ? page(1, false, 0) : page(0, false, 0));
w.plan.wanted.nike = ['11', '12', '11']; w.plan.hot.nike = ['12'];
c = new NikeCollector(w.d);
await c.details();
assert.deepEqual(w.calls.map(x => x.path), [detailPath('11'), detailPath('12')]);
await c.details(); assert.equal(w.calls.length, 2, 'čerstvý detail sa neopakuje');
w.t += 7; await c.hotOnce(); assert.equal(w.calls.length, 3); assert.equal(w.calls[2].path, detailPath('12'));
w.t += PRE_MAX_AGE / 2 + 1; await c.details(); assert.equal(w.calls.length, 5,
  'starý plán bez časovania: target = posledný detail + polovica platnosti');
w.plan.at = w.t - 100; w.t += 7; await c.hotOnce(); assert.equal(w.calls.length, 5, 'starý plán: horúce sa neobnovujú');

// plán detailov s časovaním: brána posiela `detail` = [id, target, prior, start] a počty pending/overdue.
// Prvý detail má konečný podiel dávky (inak nové zápasy vytlačia obnovu cien), štartujúci sa preskočí.
{
  const w2 = world(path => /extended/.test(path) ? page(1, false, 0) : page(0, false, 0));
  const at = w2.t;
  const stale = Array.from({length: 50}, (_, i) => ['r' + i, at - 200 + i, 1, at + 3600]);
  const fresh = Array.from({length: 10}, (_, i) => ['p' + i, 0, 0, at + 60 + i]);
  w2.plan.detail = {nike: [...stale, ...fresh, ['soon', at, 1, at + 1], ['later', at + 600, 1, at + 3600]]};
  w2.plan.overdue = {nike: 50}; w2.plan.pending = {nike: 10};
  const c2 = new NikeCollector(w2.d);
  const wl = c2.workload();
  assert.ok(Object.values(wl).every(v => typeof v === 'number'), 'workload = čísla (bounded telemetria): ' + JSON.stringify(wl));
  assert.ok(Object.keys(wl).length <= 16);
  assert.equal(wl.plan_rows, 62); assert.equal(wl.pending, 10); assert.equal(wl.due, 50); assert.equal(wl.overdue, 50);
  assert.equal(wl.first_reserve, 20); assert.equal(c2.pressure(), true, 'vypršané ceny = dopyt po vyššom tempe');
  await c2.details();
  const ids = w2.calls.map(x => /sportEventId=([^&]+)/.exec(x.path)[1]);
  assert.equal(ids.length, 60, 'dávka 60: 40 obnov + 10 prvých detailov + 10 obnov z rezervy');
  assert.deepEqual(ids.slice(0, 40), stale.slice(0, 40).map(r => r[0]), 'najstaršie ceny prvé, prvý detail má zaručených 20 miest');
  assert.deepEqual(ids.slice(40, 50), fresh.map(r => r[0]));
  assert.deepEqual(ids.slice(50), stale.slice(40).map(r => r[0]), 'rezerva sa vráti obnove, keď nové zápasy nie sú');
  assert.ok(!ids.includes('soon'), 'zápas, ktorý začne skôr než detail stihne prísť, sa preskočí');
  assert.ok(!ids.includes('later'), 'čerstvý detail sa nežiada pred targetom, ani keď je miesto');
  w2.plan.detail = {nike: [['a', at + 300, 1, at + 3600]]}; w2.plan.overdue = {nike: 0};
  assert.equal(new NikeCollector(w2.d).pressure(), false, 'bez vypršaných cien tempo nerastie');
}

// adaptívne tempo: obnova (detail) vs objavovanie (zoznam, katalóg) a platný tvar odpovede
{
  const c3 = new NikeCollector(world(() => page(0, false, 0)).d);
  assert.equal(c3.isRefresh(detailPath('1')), true);
  assert.equal(c3.isRefresh(listPath('2026-11-18', '%2Ffutbal', '')), false);
  assert.equal(c3.isRefresh(cataloguePath()), false);
  assert.equal(c3.validResponse(detailPath('1'), {sportEvents: [], markets: [], bets: []}), true);
  assert.equal(c3.validResponse(listPath('2026-11-18', '%2Ffutbal', ''), {sportEvents: [], markets: [], bets: []}), true);
  assert.equal(c3.validResponse(cataloguePath(), {menu: {items: []}}), true);
  assert.equal(c3.validResponse(listPath('2026-11-18', '%2Ffutbal', ''), {sportEvents: [], bets: []}), false,
    'bez poľa trhov to nie je odpoveď zoznamu');
  assert.equal(c3.validResponse(cataloguePath(), '<html>'), false);
  assert.equal(c3.pressure(), false, 'prázdny plán = žiadny dopyt');
}

// strop strán na kolo: dlhý reťazec sa rozdelí medzi kolá, `pass` aj `pass_started_at` ostávajú rovnaké
{
  const cat = catOf([['/futbal', 1]]);
  const w4 = world(path => /init-data\/portal/.test(path) ? cat
    : /search\/portal/.test(path) ? page(1, true, Number((/order=(\d+)/.exec(path) || [0, 0])[1]) + 1) : page(1, false, 0),
    {cfg: {nike_rps: 1, nike_round_sec: 10}});        // budget = round(1 × 10 / 3) = 3 strany na kolo
  const c4 = new NikeCollector(w4.d);
  await c4.lists();
  const firstPages = w4.sent.filter(x => /search\/portal/.test(x.url));
  assert.equal(firstPages.length, 3, 'kolo vydá najviac strop strán');
  assert.equal(c4.pass && c4.pass.pages, 3, 'prechod ostáva otvorený, ďalšie kolo pokračuje');
  const pid = /[?&]pass=(\d+)/.exec(firstPages[0].url)[1];
  const started = /pass_started_at=([\d.]+)/.exec(firstPages[0].url)[1];
  let rounds = 1;
  while (c4.pass && rounds < 60) { await c4.lists(); rounds++; }
  const pages = w4.sent.filter(x => /search\/portal/.test(x.url));
  assert.equal(pages.length, nDays * MAX_PAGES, 'celý dlhý reťazec (deň × menu × MAX_PAGES)');
  assert.ok(pages.every(x => x.url.includes('pass=' + pid) && x.url.includes('pass_started_at=' + started)),
    'jeden prechod: rovnaké id aj začiatok');
  assert.ok(pages.every(x => new URL(x.url).searchParams.get('chains') === String(nDays)),
    'počet reťazcov prechodu sa nemení');
  assert.equal(c4.stat.ends.cap, nDays);
  assert.equal(rounds, Math.ceil(nDays * MAX_PAGES / 3), 'strana sa nezopakuje ani nepreskočí');
  assert.deepEqual(pages.slice(0, 4).map(x => Number(/&page=(\d+)/.exec(x.url)[1])), [0, 1, 2, 3]);
}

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

// collect_all: do brány ide surové telo (plánovanie ho nemení)
w = world(path => /init-data\/portal/.test(path) ? catOf([['/futbal', 1]]) : /search\/portal/.test(path) ? page(1, false, 0) : 404,
  {cfg: {collect_all: true}});
c = new NikeCollector(w.d); await c.lists();
assert.ok(w.sent.some(x => /search\/portal/.test(x.url) && x.data.extra === 'x' && x.data.markets.length === 2), 'collect_all posiela surové telo');

// jedno kolo: detail nesmie čakať, kým dobehne celý prechod katalógom (pred opravou išli zoznamy celé prvé)
{
  const w1 = world(path => /init-data\/portal/.test(path) ? catOf([['/futbal', 1], ['/hokej', 3], ['/tenis', 5], ['/hadzana', 11], ['/efutbal', 183]])
    : /search\/portal/.test(path) ? page(0, false, 0) : page(1, false, 0));
  w1.plan.wanted.nike = Array.from({length: 20}, (_, i) => String(900 + i));
  const c1 = new NikeCollector(w1.d);
  await c1.round();
  const lastList = w1.calls.findLastIndex(x => /search\/portal/.test(x.path));
  assert.ok(w1.calls.slice(0, lastList).some(x => /extended/.test(x.path)), 'detail štartuje skôr, než dobehne celý prechod');
  assert.equal(c1.stat.ends.done, w1.calls.filter(x => /search\/portal/.test(x.path)).length, 'reťazce dobehli s `end` (pokrytie bez straty)');
}

// SIMULÁCIA 10 minút (fake hodiny, bez siete): katalóg 31 menu × 2 dni, 240 hľadaných, strop 5/s.
// Tempo nikdy neprekročí strop, reťazce dobehnú (`end`), rotácia prejde celý katalóg a detaily
// sa obnovia všetkým hľadaným.
{
  const cat = catOf(Array.from({length: 31}, (_, i) => ['/sport' + i, i + 1]));
  const sim = world(path => /init-data\/portal/.test(path) ? cat : /search\/portal/.test(path) ? page(0, false, 0) : page(1, false, 0),
    {cfg: {nike_rps: 5, nike_round_sec: 10}});
  const ids = Array.from({length: 240}, (_, i) => String(5000 + i));
  sim.plan.wanted.nike = ids;
  const col = new NikeCollector(sim.d), t0 = sim.t;
  await col.run(() => sim.t - t0 >= 600);
  const span = sim.t - t0, calls = sim.calls, step = calls.slice(1).map((x, i) => x.t - calls[i].t);
  assert.ok(calls.length / span <= 5.05, 'tempo neprekročí strop 5/s: ' + (calls.length / span).toFixed(2));
  assert.ok(step.every(gap => gap >= 0.199), 'obe vetvy zdieľajú minimálny odstup 0,2 s (margin 1 / rate)');
  assert.ok(Math.max(...step) <= 12, 'žiadne dlhé ticho: kolo bez práce čaká 1 s (' + Math.max(...step).toFixed(2) + ' s)');
  const lists = sim.sent.filter(x => /search\/portal/.test(x.url)), byPass = new Map();
  for (const x of lists) {
    const m = /&pass=([^&]+)&pass_started_at=([\d.]+)&page=(\d+)&chains=(\d+)(&end=(\w+))?$/.exec(x.url);
    assert.ok(m, 'strana nesie pass/pass_started_at/page/chains: ' + x.url);
    const p = byPass.get(m[1]) || {chains: Number(m[4]), started: Number(m[2]), pages: 0, ends: 0};
    assert.equal(p.chains, Number(m[4]), 'ten istý prechod nemení počet reťazcov');
    assert.equal(p.started, Number(m[2]), 'ten istý prechod nemení pass_started_at');
    p.pages++; if (m[6] === 'done') p.ends++;
    byPass.set(m[1], p);
  }
  for (const [pid, p] of byPass) {
    assert.equal(p.pages, p.chains, `prechod ${pid}: ${p.pages} z ${p.chains} strán`);
    assert.equal(p.ends, p.chains, `prechod ${pid}: každý reťazec má end=done`);
  }
  assert.equal(col.stat.cut, 0);
  const menus = new Set(lists.map(x => decodeURIComponent(/[?&]menu=([^&]*)/.exec(x.url)[1])));
  assert.equal(menus.size, 31, 'rotácia prejde celý katalóg');
  const at = new Map();
  for (const x of calls) if (/extended/.test(x.path)) { const id = /sportEventId=([^&]+)/.exec(x.path)[1]; at.set(id, [...(at.get(id) || []), x.t]); }
  assert.equal(at.size, ids.length, 'každý hľadaný zápas sa obnovil');
  const detailCalls = calls.filter(x => /extended/.test(x.path));
  const firstRound = new Set(detailCalls.slice(0, ids.length).map(x => /sportEventId=([^&]+)/.exec(x.path)[1]));
  assert.equal(firstRound.size, ids.length, 'fair rotácia: každý zápas dostane prvý detail skôr, než sa niektorý obnoví druhýkrát');
  const avg = id => { const a = at.get(id); return a.length > 1 ? (a.at(-1) - a[0]) / (a.length - 1) : Infinity; };
  const mean = a => a.reduce((x, y) => x + y, 0) / a.length;
  const worst = Math.max(...ids.map(avg));
  const total = mean(ids.map(avg));
  console.log('simulácia 10 min:', JSON.stringify({rate: +(calls.length / span).toFixed(2), maxGap: +Math.max(...step).toFixed(2),
    menus: menus.size, passes: byPass.size, mean: +total.toFixed(1), worst: +worst.toFixed(1)}));
  assert.ok(ids.every(id => at.get(id).length >= 2), 'každý zápas sa obnovil aspoň dvakrát');
  // 240 zápasov × 60 s cieľ = 4/s len na obnovu; so zoznammi je 5/s strop pod dopytom, preto sa
  // interval drží podľa tempa a priorít (najstarší target prvý), nie podľa max_age pre všetkých
  assert.ok(total <= 150, 'obnova je daná tempom a targetom (' + total.toFixed(0) + ' s mediánovo)');
}

// pass_started_at = začiatok prechodu v jednotkách captured_at (s). Detail, ktorý sa stihol počas prechodu
// a pred prvou odpoveďou strany, musí byť >= pass_started_at – inak ho brána pri `_settle` berie ako
// starší než prechod a zápas môže zmazať. Značka ide na každú stranu prechodu, do požiadavky nie.
{
  const w2 = world(async (path, ww) => {
    if (/init-data\/portal/.test(path)) return catOf([['/futbal', 1]]);
    if (/search\/portal/.test(path)) { ww.t += 1; return page(0, false, 0); }   // strana odpovie až o 1 s
    return page(1, false, 0);
  });
  w2.plan.wanted.nike = ['77'];
  const c2 = new NikeCollector(w2.d);
  await c2.round();
  const pages = w2.sent.filter(x => /search\/portal/.test(x.url));
  const marks = pages.map(x => Number(/[?&]pass_started_at=([^&]+)/.exec(x.url)[1]));
  assert.equal(pages.length, 2, 'jedno menu × dva dni = dve strany');
  assert.ok(marks.every(Number.isFinite) && marks.every(m => m === marks[0]), 'každá strana prechodu nesie ten istý pass_started_at');
  assert.ok(pages.every(x => /&pass=\d+&pass_started_at=[\d.]+&page=0&chains=2&end=done$/.test(x.url)), 'pôvodné značky ostávajú (spätná kompatibilita)');
  const detailAt = w2.sent.find(x => /extended/.test(x.url)).captured_at;
  const firstPageAt = Math.min(...pages.map(x => x.captured_at));
  assert.ok(detailAt >= marks[0] - 1e-9, 'detail počas prechodu nie je starší než pass_started_at: ' + detailAt + ' >= ' + marks[0]);
  assert.ok(marks[0] < firstPageAt, 'pass_started_at je začiatok prechodu, nie prvá odpoveď strany: ' + marks[0] + ' < ' + firstPageAt);
  assert.ok(w2.calls.every(x => !/pass_started_at/.test(x.path)), 'pass_started_at nejde do požiadavky');
}

// 429 vlna: súbežné odpovede jednej vlny zablokujú, uložia a nahlásia raz; ďalšie neznížia strop
// ani neposunú pauzu. Prvý signál sa nezahodí a nový signál po vypršaní pauzy platí.
{
  let started = 0, release; const gate = new Promise(r => { release = r; });
  const seen = [], said = []; let saves = 0;
  const w3 = world(async (path, ww) => {
    started++; if (started === 5) release();      // päť požiadaviek naraz vo vzduchu
    await gate;
    ww.t += 0.1; seen.push(ww.t);                  // odpovede dorazia v rôznych časoch
    return 429;
  });
  w3.d.save = o => { saves++; w3.saved = o; };
  w3.d.say = m => said.push(m);
  const c3 = new NikeCollector(w3.d);
  await Promise.all(Array.from({length: 5}, (_, i) => c3.detail(String(100 + i))));
  assert.equal(saves, 1, 'blokácia sa uloží raz');
  assert.equal(w3.sent.filter(x => /__surebet_blocked/.test(x.url)).length, 1, 'hlásenie raz');
  assert.equal(said.length, 1, 'oznam raz');
  assert.ok(Math.abs(c3.cap - 3.75) < 1e-9, 'strop klesne raz (3,75), nie päťkrát');
  assert.ok(c3.blockedUntil >= Math.min(...seen) + 1800 && c3.blockedUntil <= Math.max(...seen) + 1800, 'pauza z prvého signálu, nie predĺžená');
  const calls = w3.calls.length; await c3.get('/x'); assert.equal(w3.calls.length, calls, 'počas blokovania žiadna požiadavka');
  w3.t = c3.blockedUntil + 1;                      // po vypršaní pauzy je to nový signál
  assert.equal(await c3.get('/x'), null);
  assert.equal(w3.sent.filter(x => /__surebet_blocked/.test(x.url)).length, 2, 'nová blokácia po vypršaní sa nahlási');
  assert.ok(Math.abs(c3.cap - 2.8125) < 1e-9, 'ďalší strop 75 %');
}
console.log('nike: všetky testy prešli ✅');
