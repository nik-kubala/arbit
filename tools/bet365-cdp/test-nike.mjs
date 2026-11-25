// Testy zberača Niké bez siete a bez Chrome: atrapa stránky odpovedá na výrazy fetch.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import zlib from 'node:zlib';
import {NikeCollector, trimNike, listPath, detailPath, days, fetchExpression, menuSlugs, PAGE_LIMIT, MAX_PAGES, MENUS,
  NIKE_ORIGIN} from './nike.mjs';

// Katalóg menu z reálneho záznamu (HAR 18. 11. 2026, vetva feat/nike-ingestion): init-data/portal má tvar
// {menu: {items: [{slug, sportId, items: [...]}, …]}}. Bez siete; slúži len na tvar, nie na kurzy.
const FIX = JSON.parse(zlib.gunzipSync(fs.readFileSync(new URL('../../surebet/bookmakers/nike/fixtures/prematch.json.gz', import.meta.url))));
const CAT = FIX.catalogue;
const catOf = slots => ({menu: {items: slots.map(([slug, sportId]) => ({slug, sportId, items: [{slug: slug + '/liga', sportId}]}))}});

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
assert.ok(w.calls.every(x => !/pass=|page=|chains=|end=/.test(x.path)), 'značky idú len do uploadu, nie do požiadavky');
assert.ok(w.sent.every(x => x.url.startsWith(NIKE_ORIGIN + '/api-gw/nikeone/v1/') && x.body === null && x.captured_at > 0));
assert.equal(c.stat.ends.done, nDays * 4);
const ts = w.calls.map(x => x.t).sort((a, b) => a - b);
assert.ok(ts.every((x, i) => !i || x - ts[i - 1] >= 0.2), 'začiatky požiadaviek najmenej 0,2 s od seba (5/s)');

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
c = new NikeCollector(w.d); await c.lists();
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
