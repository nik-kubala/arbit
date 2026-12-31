// Testy zberača Niké bez siete a bez Chrome: atrapa stránky odpovedá na výrazy fetch.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import zlib from 'node:zlib';
import {runInNewContext} from 'node:vm';
import {NikeCollector, trimNike, listPath, listMultiPath, detailPath, days, fetchExpression, menuSlugs, cataloguePath, PAGE_LIMIT,
  MAX_PAGES, MENUS, PRE_MAX_AGE, UNIFIED_MAX_AGE, NIKE_ORIGIN} from './nike.mjs';

// Katalóg menu z reálneho záznamu (HAR 18. 11. 2026, vetva feat/nike-ingestion): init-data/portal má tvar
// {menu: {items: [{slug, sportId, items: [...]}, …]}}. Bez siete; slúži len na tvar, nie na kurzy.
const FIX = JSON.parse(zlib.gunzipSync(fs.readFileSync(new URL('../../surebet/bookmakers/nike/fixtures/prematch.json.gz', import.meta.url))));
const CAT = FIX.catalogue;
const catOf = slots => ({menu: {items: slots.map(([slug, sportId]) => ({slug, sportId, items: [{slug: slug + '/liga', sportId}]}))}});

function world(handler, extra = {}) {
  const w = {t: 1000, sent: [], calls: [], saved: null, plan: {at: 1000, wanted: {nike: []}, hot: {nike: []}}};
  w.d = {now: () => w.t, sleep: ms => new Promise(resolve => setImmediate(() => { w.t += ms / 1000; resolve(); })),
    upload: async item => { w.sent.push(item); return true; }, plan: () => w.plan, say: () => {},
    cfg: {nike_rps: 5, nike_round_sec: 20, nike_list_mode: 'date', ...extra.cfg}, load: () => extra.state || {}, save: o => { w.saved = o; },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      w.calls.push({path, t: w.t});
      const r = await handler(path, w);
      return JSON.stringify(typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)});
    }};
  return w;
}

// Čítame iba nezávislú lokálnu snímku. Bežné zaradenie uploadu (undefined) nie je ACK.
{
  const native = FIX.details[0], id = String(native.sportEvents[0].sportEventId);
  const empty = {sportEvents: [], bets: [], markets: [], extra: 'private-canary'};
  let data = empty;
  const w = world(() => data, {cfg: {collect_all: true}});
  const c = new NikeCollector({...w.d, generation: 7, networkPaced: true,
    upload: async (item, opts) => { assert.equal(opts, undefined); w.sent.push(item); }});
  const sample = () => c.emptyDetailSnapshot?.(w.t, 7);
  w.plan.detail = {nike: [[id, 0, 0, null, null, 0, 0, 0, 0]]};
  await c.details();
  const first = sample();
  assert.equal(first?.current?.total, 1, 'chýba počítadlo prázdnych detailov');
  assert.equal(first.previous, null);
  w.t += 5;
  data = {...empty, bets: [{}], markets: [{}], boxes: [{}], hasMoreBets: true};
  // #102: nový začiatok zo zoznamu ruší odstup prázdneho detailu, preto kolo pošle detail znova.
  w.plan.detail = {nike: [[id, 0, 0, 5000, null, 0, 0, 0, 0]]};
  await c.details();
  w.t += 10;
  data = empty;
  await c.detail(id);
  w.t += 60;
  await c.detail(id);
  w.t += 90;
  await c.detail(id);
  await c.detail('33');
  assert.deepEqual(sample().current, {
    partial_window: 1, total: 6, raw_empty: 6, trim_only: 0,
    with_bets: 1, with_markets: 1, with_boxes: 1, more_bets: 1,
    first: 2, recheck: 0, partial: 0, refresh: 0, hot: 0, c4: 0, legacy: 0, unknown: 4,
    distinct: 2, repeat: 4, untracked: 0, overflow: 0,
    gap_lt10s: 1, gap_10_59s: 1, gap_60_89s: 1, gap_ge90s: 1, later_single_match: 0,
  });
  assert.equal(first.current.total, 1);
  first.current.total = -1;
  assert.equal(sample().current.total, 6);
  assert.equal(c.emptyDetailSnapshot(w.t, 8), null);
  assert.equal(c.lastDetail.get(id), w.t);
  assert.equal(c.stat.details, 6);
  assert.equal(w.calls.length, 6);
  assert.deepEqual(w.sent[0], {url: NIKE_ORIGIN + detailPath(id), body: null, data: empty, captured_at: 1000});
  assert.ok(!JSON.stringify(c.state()).includes('empty_details'));
  w.t++;
  for (const sportEvents of [[null], [{sportEventId: 'other'}], [...native.sportEvents, ...native.sportEvents]]) {
    data = {...native, sportEvents};
    await c.detail(id);
  }
  assert.equal(sample().current.later_single_match, 0);
  data = native;
  await c.detail(id);
  await c.detail(id);
  assert.equal(sample().current.later_single_match, 1);
  assert.deepEqual(w.sent.at(-1).data, native);
  assert.equal(w.sent.length, 11);
  w.t = 1199.999;
  assert.equal(sample().current.total, 6);
  w.t = 1200;
  data = empty;
  await c.detail(id);
  const rotated = sample();
  assert.equal(rotated.previous.total, 6);
  assert.equal(rotated.current.distinct, 1);
  assert.equal(rotated.current.partial_window, 0);
  assert.equal(rotated.current.repeat, 0);
  assert.equal(rotated.current.later_single_match, 0);
  w.t = 1801;
  assert.equal(sample().previous, null);
  assert.equal(sample().current.total, 0);
  w.t = 1799;
  assert.equal(sample(), null);
  assert.equal(c.emptyDetailSnapshot(NaN, 7), null);
  w.t = 1802;
  assert.equal(sample().current.partial_window, 1);
  c.disposed = true;
  assert.equal(sample(), null);
}

// Rovnakých 89 zachytení za 618 s rozdelených medzi tri okná. Snímky nesmú čítať hodiny navyše.
for (const distinct of [false, true]) {
  const replay = async generation => {
    const w = world(() => ({sportEvents: [], markets: [], bets: []}));
    let reads = 0;
    const c = new NikeCollector({...w.d, generation, networkPaced: true, now: () => { reads++; return w.t; }});
    const windows = [];
    for (let i = 1; i <= 89; i++) {
      w.t = 1019 + i * 618 / 89;
      // #102: okno prázdnych detailov je krátke (30 s), preto každé kolo nesie novší začiatok zo
      // zoznamu – je to skutočná zmena overview, cesta plán -> lane ostáva pokrytá a počty okien sa menia len časom.
      w.plan = {at: w.t, detail: {nike: [[distinct ? String(i) : '1', 0, 0, w.t + 600 + i, null, 0, 0, 0, 0]]}};
      await c.details();
      const sample = c.emptyDetailSnapshot(w.t, generation);
      if (generation === undefined) assert.equal(sample, null);
      else if ([26, 69, 89].includes(i)) windows.push(sample.current);
      else if (i === 27 || i === 70) assert.deepEqual(sample.previous, windows.at(-1));
    }
    if (generation) assert.deepEqual(windows.map(s => [s.total, s.distinct, s.repeat]), distinct
      ? [[26, 26, 0], [43, 43, 0], [20, 20, 0]] : [[26, 1, 25], [43, 1, 42], [20, 1, 19]]);
    assert.equal(w.calls.length, 89);
    return {reads, calls: w.calls, sent: w.sent, stat: c.stat, last: c.lastDetail, attempt: c.attempt};
  };
  assert.deepEqual(await replay(9), await replay(undefined));
}

// Neskorá odpoveď starej epizódy nesmie prejsť do novej ani pri opätovnom použití závislostí.
{
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const w = world(async () => { await gate; return {sportEvents: [], markets: [], bets: []}; });
  Object.assign(w.d, {generation: 7, networkPaced: true});
  const old = new NikeCollector(w.d);
  const stale = old.detail('91');
  w.d.generation = 8;
  const current = new NikeCollector(w.d);
  release();
  await stale;
  assert.equal(old.emptyDetailSnapshot(w.t, 8), null);
  assert.equal(old.emptyDetailSnapshot(w.t, 7), null);
  assert.equal(current.emptyDetailSnapshot(w.t, 8).current.total, 0);
  await current.detail('91');
  assert.equal(current.emptyDetailSnapshot(w.t, 8).current.distinct, 1);
  assert.equal(w.calls.length, 2);
}

// Rozhoduje pôvodná požiadavka. Rovnaký bulk fetch môže až dodatočne získať C4 čakateľa.
{
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const empty = {sportEvents: [], bets: [], markets: []};
  const w = world(async () => { await gate; return empty; });
  const opts = [];
  const c = new NikeCollector({...w.d, networkPaced: true, generation: 2,
    upload: async (item, option) => { w.sent.push(item); opts.push(option); return option ? false : undefined; }});
  w.plan.detail = {nike: [['71', 0, 0, null, null, 700, 0, 0, 0]]};
  const bulk = c.details();
  await new Promise(resolve => setImmediate(resolve));
  const verify = c.verifyFixture({fixture_id: '71', deadline_at: w.t + 4});
  w.plan.detail = {nike: []};
  release();
  await bulk;
  assert.equal((await verify).status, 'fetch_failed');
  assert.equal(w.calls.length, 1);
  assert.deepEqual(opts, [{waitForReceipt: true}]);
  assert.equal(c.lastDetail.has('71'), false);
  assert.equal((await c.verifyFixture({fixture_id: '72', deadline_at: w.t + 4})).status, 'fetch_failed');
  w.plan.detail = {nike: [['73', 0, 1, null, null, 700, 1, 0, 0], ['74', 0, 1, null, 1, 700, 0, 0, 1]]};
  await c.details();
  w.plan.hot = {nike: ['75']};
  await c.hotOnce();
  delete w.plan.detail;
  w.plan.wanted = {nike: ['76']};
  await c.details();
  const s = c.emptyDetailSnapshot(w.t, 2).current;
  assert.deepEqual([s.total, s.recheck, s.c4, s.partial, s.refresh, s.hot, s.legacy], [6, 1, 1, 1, 1, 1, 1]);
  assert.equal(w.calls.length, 6);
  assert.equal(w.sent.length, 6);
  assert.equal(c.stat.details, 4);
  assert.equal(c.stat.verifyFail, 2);
}

// Úplne prázdna odpoveď a neobjektové prvky odfiltrované až lokálne majú rôzny pôvod.
for (const collect_all of [false, true]) {
  let data = {sportEvents: [null, 'private-canary'], bets: [], markets: []};
  const w = world(() => data, {cfg: {collect_all}});
  const c = new NikeCollector({...w.d, networkPaced: true, generation: 4});
  await c.detail('81');
  assert.deepEqual(w.sent[0].data.sportEvents, collect_all ? data.sportEvents : []);
  data = {...data, sportEvents: []};
  await c.get(listPath('', 'x', 0));
  await c.detail('82', () => false);
  data = {...data, markets: null};
  await c.detail('83');
  const s = c.emptyDetailSnapshot(w.t, 4).current;
  assert.equal(s.total, collect_all ? 0 : 1);
  assert.equal(s.trim_only, s.total);
  assert.equal(s.raw_empty, 0);
  assert.deepEqual([w.calls.length, w.sent.length, c.stat.fail], [3, 2, 1]);
}

// Ochrana pamäte: neznáme položky po naplnení nemôžu nafúknuť počet unikátnych zápasov.
{
  const w = world(() => ({sportEvents: [], markets: [], bets: [], 'private-canary': ['private-canary']}));
  const c = new NikeCollector({...w.d, generation: 8, networkPaced: true});
  for (let i = 1; i <= 2049; i++) await c.detail(String(i));
  await c.detail('2049');
  await c.detail('1');
  for (const id of ['__proto__', 'private-canary', '1'.repeat(10000)]) await c.detail(id, null, {reason: id});
  const s = c.emptyDetailSnapshot(w.t, 8).current;
  assert.deepEqual([s.total, s.distinct, s.repeat, s.overflow, s.untracked], [2054, 2048, 1, 2, 3]);
  assert.ok(Object.values(s).every(Number.isSafeInteger));
  assert.ok(!JSON.stringify(s).includes('private-canary'));
  assert.equal(w.calls.length, 2054);
  assert.equal(w.sent.length, 2054);
}

// A slow Gateway must not turn a successful capture into an evicted upload.
{
  const w = world(() => FIX.details[0]);
  const uploadQueue = {up: {queue: [], bytes: 0}, budget: {keep: 120, bytes: 24 * 1024 * 1024}};
  const c = new NikeCollector({...w.d, uploadQueue, networkPaced: true});
  w.plan.detail = {nike: [['123', 0, 0, null, null, 0]]};
  uploadQueue.up.queue.length = 94;
  await c.details();
  assert.equal(w.calls.length, 0);
  assert.equal(c.attempt.has('123'), false);
  uploadQueue.up.queue.length = 0;
  uploadQueue.up.bytes = 19 * 1024 * 1024;
  await c.details();
  assert.equal(w.calls.length, 0);
  await c.detail('456', () => true, {waitForReceipt: true});
  assert.equal(w.calls.length, 1, 'C4 must not wait behind bulk uploads');
  uploadQueue.up.bytes = 0;
  await c.details();
  assert.equal(w.calls.length, 2);
  assert.ok(w.calls[1].path.endsWith('=123'));
}

// Neúspešný fetch sám nepreukazuje stratu karty. Stav kontextu zisťujeme lokálne, bez požiadavky na web.
for (const [origin, expected] of [[NIKE_ORIGIN, 'stopped'], ['https://example.invalid', 'page']]) {
  const w = world(() => 0);
  const c = new NikeCollector({...w.d, evalAsync: async expr => {
    assert.equal(expr, 'location.origin'); return origin;
  }});
  c.pageFail = 8; c.round = c.hotOnce = async () => {};
  assert.equal(await c.run(() => w.t > 1000), expected);
}
const page = (n, more, order) => ({hasMoreBets: more, maxBoxOrder: order, extra: 'x',
  sportEvents: Array.from({length: n}, (_, i) => ({sportEventId: 's' + i, participants: ['A', 'B'], expiration: 1, isLive: false, sportId: 1, tournamentName: 'L', junk: 1})),
  markets: [{marketId: 1, name: 'Zápas', z: 1}, {marketId: 2, name: 'Presný výsledok'}],
  bets: [{betId: 'b1', marketId: 1, sportEventId: 's0', header: [], selectionGrid: [], junk: 1}, {betId: 'b2', marketId: 2, sportEventId: 's0'}]});

// CDP vracia hodnotu priamo. Aj netypické znaky a neznáme polia musia dôjsť až do uploadu.
{
  const raw = {...FIX.details[0], note: '"\\\nŽ'};
  const w = world(() => null);
  const c = new NikeCollector({...w.d, networkPaced: true, cfg: {collect_all: true},
    evalAsync: expr => runInNewContext(expr, {location: {hostname: 'www.nike.sk'}, AbortSignal,
      fetch: async () => new Response(JSON.stringify(raw))})});
  await c.detail('full');
  assert.deepEqual(w.sent[0]?.data, raw, 'CDP zachová celý obsah detailu');
}

// Veľký detail musí prejsť aj cez komprimovaný kanál vrátane neznámych polí.
{
  const raw = {...FIX.details[0], note: 'Ž😀"\\'.repeat(10000)};
  const w = world(() => null);
  let bytes;
  const c = new NikeCollector({...w.d, networkPaced: true, cfg: {collect_all: true},
    evalAsync: async expr => {
      const payload = await runInNewContext(expr, {location: {hostname: 'www.nike.sk'},
        AbortSignal, Response, CompressionStream, Blob, btoa,
        fetch: async () => new Response(JSON.stringify(raw))});
      bytes = JSON.stringify(payload).length;
      return payload;
    }});
  await c.detail('long');
  assert.deepEqual(w.sent[0]?.data, raw, 'kompresia nesmie zmeniť text ani odstrániť polia');
  assert.ok(bytes < JSON.stringify(raw).length / 2);
}

// Extra detail patrí až za všetky splatné vrátane pozadia. Zastaraný alebo fuzzy signál nestačí.
{
  const w = world(() => null);
  const c = new NikeCollector(w.d);
  const row = (id, age, keys = 1) => [id, 0, 1, w.t + 1200, 0, w.t - age, 0, 0, keys];
  const entry = {bookmaker_count: 2, compatible_market_families: 1, identity_provenance: 'verified_anchor'};
  const snap = {fixtures: {a: entry, fuzzy: {...entry, identity_provenance: 'diagnostic_high'}}};
  w.plan.overlap = {nike: snap};
  w.plan.detail = {nike: [row('a', 8), row('fuzzy', 12), row('bg', 250, 0)]};
  assert.equal(c.nextPriority(c.rows(), w.t)[0].id, 'bg');
  const tried = new Set(['bg']);
  assert.equal(c.nextPriority(c.rows(), w.t, tried)?.[0].id, 'a');
  snap.stale = true;
  assert.equal(c.nextPriority(c.rows(), w.t, tried), null);
  snap.stale = false;
  entry.compatible_market_families = 0;
  assert.equal(c.nextPriority(c.rows(), w.t, tried), null);
}

// Pri plnej dávke drží tempo sieťový permit. Prázdne kolo musí naopak uspať slučku.
{
  const w = world((_, w) => { w.t += 0.1; return page(1, false, 1); });
  const c = new NikeCollector({...w.d, networkPaced: true});
  c.listAt = w.t;
  w.plan.detail = {nike: Array.from({length: c.batch + 1}, (_, i) =>
    [`due${i}`, 0, 1, w.t + 3600, 5, w.t - 400, 0, 0, 5])};
  await c.run(() => c.stat.rounds >= 3);
  assert.equal(w.calls.length, c.batch + 1);
  assert.ok(w.calls[c.batch].t - w.calls[c.batch - 1].t < 0.2, 'splatný detail nečaká jednu sekundu navyše');
  assert.ok(w.t - w.calls.at(-1).t >= 2, 'neúplná a prázdna dávka zachovajú spánok');
}

{
  const w = world(() => null, {cfg: {freshness_mode: 'unified_300s'}});
  const c = new NikeCollector(w.d);
  // 12 h horizont (`h6_24 = 120 s`): testuje váhu počtu kľúčov, dobehnutie starnutím pred TTL aj fair lane.
  const row = (id, age, keys) => [id, 0, 1, w.t + 43200, 0, w.t - age, 0, 0, keys];
  w.plan.detail = {nike: [row('thin', 140, 1), row('rich', 130, 45), row('fresh', 20, 60)]};
  c.turn = 2;
  assert.equal(c.nextPriority(c.rows(), w.t)[0].id, 'rich', 'počet použiteľných kľúčov rozhoduje aj pred expiráciou');
  w.plan.detail = {nike: [row('thin', 270, 1), row('rich', 125, 45)]};
  assert.equal(c.nextPriority(c.rows(), w.t)[0].id, 'thin', 'starý detail dobehne bohatý ešte pred TTL');
  c.turn = 0;
  w.plan.detail = {nike: [row('old', 190, 1), row('rich', 135, 45)]};
  const [picked, lane] = c.nextPriority(c.rows(), w.t);
  assert.equal(picked.id, 'old');
  assert.equal(lane, 'fair');
}

{
  const w = world(() => null, {cfg: {freshness_mode: 'unified_300s'}});
  const c = new NikeCollector(w.d);
  c.turn = 2;
  w.plan.detail = {nike: [
    ['rich', 0, 1, w.t + 7200, 0, w.t - 110, 0, 0, 64],
    ['thin', 0, 1, w.t + 7200, 0, w.t - 119, 0, 0, 1],
  ]};
  assert.equal(c.nextPriority(c.rows(), w.t)[0].id, 'thin', 'tesne pred lehotou rozhoduje termín, nie počet kľúčov');
  c.pending.set('thin', Promise.resolve());
  assert.equal(c.nextPriority(c.rows(), w.t)[0].id, 'rich');
}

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

// Prvý detail a najstaršie pozadie majú kapacitu aj pri trvalom dlhu vyššej priority.
{
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 1}});
  const at = w.t;
  const background = Array.from({length: 10}, (_, i) => [`b${i}`, at - 900 + i, 1, at + 86400, 0, at - 960 + i]);
  const first = Array.from({length: 10}, (_, i) => [`n${i}`, 0, 0, at + 3600 + i, null, 0]);
  const soon = Array.from({length: 50}, (_, i) => [`s${i}`, at - 100, 1, at + 450 + i, 5, at - 160]);
  const far = Array.from({length: 50}, (_, i) => [`f${i}`, at - 100, 1, at + 86400 + i, 12, at - 160]);
  w.plan.detail = {nike: [...far, ...soon, ...background, ...first, ['started', 0, 1, at + 1, 200, at - 999]]};
  const c = new NikeCollector(w.d);
  await c.details();
  const ids = w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'));
  assert.equal(ids.length, 60);
  assert.ok(ids.includes('s0') && (!ids.includes('f0') || ids.indexOf('s0') < ids.indexOf('f0')),
    'takmer začínajúci zápas má prednosť pred vyšším výnosom vzdialeného');
  for (const id of [...first, ...background].map(r => r[0])) assert.ok(ids.includes(id), id);
  assert.ok(!ids.includes('started'));
}

// Rýchle 404 nesmú opakovaním odobrať kapacitu ostatným prioritným detailom.
{
  const w = world(path => /sportEventId=bad/.test(path) ? 404 : page(1, false, 0), {cfg: {nike_rps: 1}});
  const row = (id, keys) => [id, 0, 1, w.t + 300, keys, w.t - 200];
  w.plan.detail = {nike: [...Array.from({length: 3}, (_, i) => row(`bad${i}`, 100)),
    ...Array.from({length: 12}, (_, i) => row(`ok${i}`, 5))]};
  await new NikeCollector(w.d).details();
  const ids = w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'));
  assert.equal(ids.length, 15);
  assert.equal(new Set(ids).size, ids.length, 'každé ID najviac raz za kolo aj pri 404');
}

// Kým detail čaká na tempo, nová explicitná hlavička ho môže vyradiť z plánu.
{
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 1}});
  const at = w.t, keep = ['kept', 0, 1, at + 300, 5, at - 200];
  w.plan.detail = {nike: [['removed', 0, 1, at + 240, 100, at - 500], keep]};
  const sleep = w.d.sleep;
  w.d.sleep = async ms => {
    w.plan.detail = {nike: [keep]};
    await sleep(ms);
  };
  const c = new NikeCollector(w.d);
  c.adaptive.last = at;
  await c.details();
  assert.deepEqual(w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId')), ['kept']);
  assert.deepEqual(c.lanes, {fair: 1, first: 0, useful: 0, incomplete: 0}, 'zrušenie nespotrebuje rezervovaný slot');
}

// adaptívne tempo: obnova (detail) vs objavovanie (zoznam, katalóg) a platný tvar odpovede
{
  const c3 = new NikeCollector(world(() => page(0, false, 0)).d);
  assert.equal(c3.isRefresh(detailPath('1')), true);
  assert.equal(c3.isRefresh(listPath('2026-11-18', '%2Ffutbal', '')), false);
  assert.equal(c3.isRefresh(cataloguePath()), false);
  assert.equal(c3.validResponse(detailPath('1'), {sportEvents: [], markets: [], bets: []}), true);
  assert.equal(c3.validResponse(cataloguePath(), {menu: {items: []}}), true);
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
  const openPassId = col.pass?.id;
  let completedPasses = 0;
  for (const [pid, p] of byPass) {
    if (pid === openPassId) {
      assert.ok(p.pages > 0 && p.pages < p.chains, `prerušený prechod ${pid} sa zastavil pri stopped()`);
      assert.equal(p.ends, p.pages, `každá dokončená 1-stranová vetva prerušeného prechodu má end=done`);
      continue;
    }
    completedPasses++;
    assert.equal(p.pages, p.chains, `prechod ${pid}: ${p.pages} z ${p.chains} strán`);
    assert.equal(p.ends, p.chains, `prechod ${pid}: každý reťazec má end=done`);
  }
  assert.ok(completedPasses >= 35, 'prechody pred stopom dobehli celé: ' + completedPasses);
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

// -----------------------------------------------------------------------------------------------
// Čerstvosť 4. 12. 2026: schéma konca stránkovania a oddelenie technického stropu od povolenia.
// `done` vyžaduje doslovný boolean false; typovo zlý kurzor / regresia kurzora = koniec bez `done`.
{
  // hasMoreBets nie je doslovný boolean -> reťazec končí bez `done` (brána nedostane dôkaz konca)
  for (const [bad, name] of [[undefined, 'missing'], ['false', 'string'], [null, 'null'], [1, 'number'], [0, 'zero']]) {
    const wb = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path) ? {...page(0, false, 0), hasMoreBets: bad} : 404);
    const cb = new NikeCollector(wb.d); await cb.lists();
    assert.equal(cb.stat.ends.invalid, nDays, `hasMoreBets ${name} = koniec 'invalid', nie 'done'`);
    assert.equal(cb.stat.ends.done || 0, 0, 'bez done');
    assert.equal(wb.sent.filter(x => /search\/portal/.test(x.url) && /&end=done/.test(x.url)).length, 0,
      `hasMoreBets ${name}: brána nesmie dostať end=done`);
  }
  // doslovné false ostáva autoritatívny koniec aj na prázdnej strane – autoritu rádov má brána, nie zberač
  {
    const wb = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path) ? page(0, false, 0) : 404);
    const cb = new NikeCollector(wb.d); await cb.lists();
    assert.equal(cb.stat.ends.done, nDays, 'doslovné hasMoreBets=false = done aj s prázdnymi poliami');
  }
  // kurzor musí byť celé číslo v rozsahu natívnych poradí; text, null alebo nezmysel = 'no-cursor'
  for (const [cur, name] of [['60', 'string'], [null, 'null'], [1e16, 'huge'], [0.5, 'fractional']]) {
    const wb = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path) ? page(1, true, cur) : 404);
    const cb = new NikeCollector(wb.d); await cb.lists();
    assert.equal(cb.stat.ends['no-cursor'], nDays, `kurzor ${name} = koniec 'no-cursor'`);
  }
  // zacyklenie kurzora (návrat k staršiemu) = koniec 'repeat' hneď, žiadna ďalšia strana; zatiaľ
  // nevidený menší kurzor pokračuje, lebo monotónnosť medzi stranami nie je dokázaná (HAR 18. 11. 2026)
  {
    const wb = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path)
      ? (/order=&/.test(path) ? page(1, true, 50) : /order=50&/.test(path) ? page(1, true, 40) : page(1, true, 50)) : 404);
    const cb = new NikeCollector(wb.d); await cb.lists();
    assert.equal(cb.stat.ends.repeat, nDays, 'návrat ku kurzoru 50 po 40 = zacyklenie, koniec reťazca');
    assert.equal(wb.calls.filter(x => /search/.test(x.path)).length, 3 * nDays, 'po zacyklení sa ďalej nestránkuje');
  }
  // čiastočná stránka bez poľa markets: ceny (bets) sa nahrajú, koniec platí; mazanie posudzuje brána
  {
    const partial = page(2, false, 60); delete partial.markets;
    const wb = world(path => /init-data\/portal/.test(path) ? cat1 : /search\/portal/.test(path) ? partial : 404);
    const cb = new NikeCollector(wb.d); await cb.lists();
    const up = wb.sent.filter(x => /search\/portal/.test(x.url));
    assert.equal(up.length, nDays, 'čiastočná odpoveď s kurzami sa nezahodí');
    assert.ok(up.every(x => x.data.bets.some(b => b.betId === 'b1')), 'kurz ide do brány');
    assert.equal(cb.stat.ends.done, nDays, 'čiastočná stránka s done skončí reťazec');
  }
  // tempo: `nike_technical_max_rps` je technický strop transportu (nie povolenie), `nike_hard_max_rps` povolenie
  {
    const wb = world(() => 404, {cfg: {nike_rps: 1, nike_hard_max_rps: 8, nike_technical_max_rps: 3}});
    const cb = new NikeCollector(wb.d);
    assert.equal(cb.adaptive.hard, 3, 'explicitné povolenie oreže technický strop transportu');
    const wc = world(() => 404, {cfg: {nike_rps: 1, nike_hard_max_rps: 12}});
    assert.equal(new NikeCollector(wc.d).adaptive.hard, 12, 'povolenie do technického stropu 20/s platí celé (Wave 0 source_budgets)');
    const wd = world(() => 404, {cfg: {nike_rps: 1, nike_technical_max_rps: 50, nike_hard_max_rps: 30}});
    assert.equal(new NikeCollector(wd.d).adaptive.hard, 20, 'technický strop sa nedá zdvihnúť nad 20 konfiguráciou');
    const we = world(() => 404, {cfg: {nike_rps: 1, nike_hard_max_rps: 5}});
    assert.equal(new NikeCollector(we.d).adaptive.hard, 5, 'povolenie pod technickým stropom platí celé');
  }
  // produkčný tvar: štart/strop 1 a rast neprekročí povolenie; technická hodnota povolenie nenadobúda
  {
    const wb = world(() => 404, {cfg: {nike_rps: 1}});
    const cb = new NikeCollector(wb.d);
    assert.equal(cb.adaptive.hard, 1, 'bez explicitného povolenia je stropom nike_rps');
    assert.equal(cb.adaptive.initial, 1); assert.equal(cb.adaptive.ceiling, 1);
    assert.ok(cb.adaptive.up() <= 1, 'rast tempa riadi len povolený strop, nie technických 10/s');
  }
  // nike_rps: 0 = operátor zakázal požiadavky; nič sa nesmie odoslať (predtým sa z 0 stalo 1)
  {
    const wb = world(path => page(1, false, 0), {cfg: {nike_rps: 0}});
    const cb = new NikeCollector(wb.d);
    assert.equal(cb.adaptive.hard, 0, 'nulový rozpočet zostane nulový');
    await cb.lists();
    assert.equal(wb.calls.length, 0, 'nulový rozpočet nevydá žiadnu požiadavku');
  }
  // neplatný nike_rps = 1 (bezpečná predvolená), zlomkové tempo sa nezaokrúhľuje nahor
  {
    const wb = world(() => 404, {cfg: {nike_rps: 'blbost'}});
    assert.equal(new NikeCollector(wb.d).adaptive.hard, 1, 'nečíselný nike_rps neplatí – predvolená 1');
    const wc = world(() => 404, {cfg: {nike_rps: 0.05}});
    assert.equal(new NikeCollector(wc.d).adaptive.hard, 0.05, 'nízky rozpočet operátora sa nezdvihne na 0,2');
  }
  // znížený strop a pauza prežijú reštart procesu (uložený stav sa nesmie stratiť)
  {
    const wb = world(() => 429, {cfg: {nike_rps: 2}});
    const cb = new NikeCollector(wb.d);
    assert.equal(await cb.get('/api-gw/nikeone/v1/boxes/search/portal?x'), null);
    assert.equal(cb.cap, 1.5, 'po 429 klesne strop na 75 %');
    const wc = world(() => 404, {cfg: {nike_rps: 2}, state: wb.saved});
    const cc = new NikeCollector(wc.d);
    assert.equal(cc.cap, 1.5, 'znížený strop prežije reštart');
    assert.ok(cc.blocked(), 'pauza prežije reštart');
  }
}
// -----------------------------------------------------------------------------------------------
// Wave 1 (Nike v2): paralelný worker pool, optimalizovaný no-date/multi-menu zoznam,
// singleOk (betCount<=1), oddelenie neúplných detailov, horizon/overlap plánovanie,
// unified 300s TTL, central config a cielený publish-verify hook (C4).
{
  // 1) Paralelný pool (pool.mjs) pri 200 ms latencii a nike_rps=8: saturuje tempo bez násobenia stropu, bez duplikátov
  let inFlight = 0, maxInFlight = 0;
  const w = world(async (path, ww) => {
    inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise(r => setImmediate(() => { ww.t += 0.2; r(); }));
    inFlight--;
    return page(1, false, 0);
  }, {cfg: {nike_rps: 8, nike_hard_max_rps: 8, nike_workers: 4, nike_list_mode: 'optimized'}});
  const at = w.t;
  w.plan.detail = {nike: Array.from({length: 24}, (_, i) => [`ev${i}`, at - 100, 1, at + 1800 + i, 5, at - 200, 0, 0])};
  const c = new NikeCollector(w.d);
  await c.details();
  const ids = w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'));
  assert.equal(ids.length, 24, 'všetkých 24 detailov dokončených');
  assert.equal(new Set(ids).size, 24, 'žiadne duplicitné in-flight požiadavky');
  assert.ok(maxInFlight >= 2 && maxInFlight <= 4, `paralelný pool využil ${maxInFlight} workerov (strop 4)`);
  const gaps = w.calls.slice(1).map((x, i) => x.t - w.calls[i].t);
  assert.ok(gaps.every(g => g >= 0.124), 'zdieľaný AdaptiveRate.pace() nepovolí násobenie stropu 8/s');
  assert.equal(c.state().worker_pool.worker_limit, 4);
  assert.ok(c.state().rtt_ms.p50 >= 150, 'RTT telemetria meria latenciu');
}

{
  // 2) Paralelný pool + okamžitá brzda pri 429: rozbehnuté odpovede po zákaze sa nenahrajú
  let n = 0;
  const w = world(async () => (++n === 2 ? 429 : page(1, false, 0)),
    {cfg: {nike_rps: 8, nike_hard_max_rps: 8, nike_workers: 4}});
  const at = w.t;
  w.plan.detail = {nike: Array.from({length: 20}, (_, i) => [`blk${i}`, at - 100, 1, at + 1800 + i, 5, at - 200, 0, 0])};
  const c = new NikeCollector(w.d);
  await c.details();
  assert.ok(c.blocked(), '429 okamžite zablokuje všetky workery');
  assert.ok(w.calls.length < 10, 'zber zastavil bez dobehnutia dávky: ' + w.calls.length);
}

{
  // 3) Optimalizovaný no-date zoznam + dynamické zlučovanie malých kategórií + fail-closed fallback na date=
  const cat = catOf([['/futbal', 1], ['/hokej', 3], ['/tenis', 5], ['/sipky', 90], ['/golf', 92], ['/sach', 95]]);
  const w = world(path => {
    if (/init-data\/portal/.test(path)) return cat;
    if (/menu=%2Ffutbal/.test(path) && /order=&/.test(path)) return page(50, true, 50);
    if (/menu=%2Ffutbal/.test(path)) return page(10, false, 60);
    return page(1, false, 0);
  }, {cfg: {nike_rps: 5, nike_list_mode: 'optimized', nike_authoritative_every: 4}});
  const c = new NikeCollector(w.d);
  // Kolo 1 (učenie): bez date=, 6 športov + 1 extra strana futbalu = 7 strán (oproti 6×2+2 = 14 v date režime)
  await c.lists();
  const pass1 = w.sent.filter(x => /search\/portal/.test(x.url));
  assert.equal(pass1.length, 7, 'Pass 1 no-date: 6 športov + 2. strana futbalu');
  assert.ok(pass1.every(x => /date=&/.test(x.url) && /&scope=all&/.test(x.url)), 'upload nesie scope=all, date=');
  assert.ok(w.calls.every(x => !/scope=/.test(x.path)), 'scope=all nejde do požiadavky na Niké');
  // Kolo 2 (dynamické zlučovanie): 5 malých (<=1 strana) sa zlúči do 1 multi-menu reťazca + futbal ostane sám -> 3 strany!
  const before2 = w.sent.length;
  await c.lists();
  const pass2 = w.sent.slice(before2).filter(x => /search\/portal/.test(x.url));
  assert.equal(pass2.length, 3, 'Pass 2 multi-menu: futbal (2 strany) + 1 zlúčená skupina 5 malých športov = 3 strany');
  assert.ok(pass2.some(x => (x.url.match(/menu=/g) || []).length === 5), '5 malých športov v jednom multi-menu reťazci');
  // Kolo 3 a 4: 4. prechod vynúti periodický autoritatívny date-partitioned check
  await c.lists();
  const before4 = w.sent.length;
  while (c.pass) await c.lists();
  await c.lists();
  const pass4 = w.sent.slice(before4).filter(x => /search\/portal/.test(x.url));
  assert.ok(pass4.some(x => /date=\d{4}-\d{2}-\d{2}/.test(x.url)), 'každý N-tý prechod robí autoritatívny date= check');
  assert.ok(listMultiPath(['%2Fsipky', '%2Fgolf'], '').includes('menu=%2Fsipky&menu=%2Fgolf'));

  // Fail-closed fallback: ak bez-date reťazec narazí na cap/chybu, kategória v ďalšom kole prejde na date=
  const wfb = world(path => /init-data\/portal/.test(path) ? catOf([['/futbal', 1]])
    : /date=&/.test(path) ? 500 : page(1, false, 0),
    {cfg: {nike_rps: 5, nike_list_mode: 'optimized', nike_authoritative_every: 0}});
  const cfb = new NikeCollector(wfb.d);
  await cfb.lists();
  assert.equal(cfb.stat.cut, 1);
  await cfb.lists();
  assert.ok(wfb.calls.some(x => /date=\d{4}-\d{2}-\d{2}/.test(x.path)), 'po chybe bez-date sa kategória bezpečne vráti na date=');
}

{
  // 4) singleOk (betCount<=1): preskočí redundantný detail pred targetom, obnoví pri periodickej kontrole
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 5, nike_list_mode: 'optimized'}});
  const at = w.t;
  w.plan.detail = {nike: [
    ['single_fresh', at + 800, 1, at + 3600, 0, at - 60, 0, 1],
    ['single_verify', at - 1, 1, at + 3600, 1, at - 901, 0, 1],
    ['multi_due', at - 30, 1, at + 3600, 5, at - 150, 0, 0],
  ]};
  const c = new NikeCollector(w.d);
  await c.details();
  const ids = w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'));
  assert.ok(!ids.includes('single_fresh'), 'čerstvý 1-trhový zápas potvrdený zoznamom preskočí detail');
  assert.ok(ids.includes('single_verify'), 'po uplynutí periodického intervalu sa 1-trhový zápas overí');
  assert.ok(ids.includes('multi_due'), 'viactrhový zápas sa obnoví normálne');
  assert.ok(c.stat.singleSkipped >= 1);
}

{
  // 5) Oddelenie naozaj nových zápasov od opakovane neúplných detailov (incompleteCount > 0)
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 1, nike_workers: 1}});
  const at = w.t;
  // 5 opakovane neúplných s čerstvým pokusom (backoff 120 s) + 3 naozaj nové zápasy
  const incomplete = Array.from({length: 5}, (_, i) => [`inc${i}`, 0, 1, at + 1800 + i, null, at - 30, 2, 0]);
  const brandNew = Array.from({length: 3}, (_, i) => [`new${i}`, 0, 0, at + 7200 + i, null, 0, 0, 0]);
  w.plan.detail = {nike: [...incomplete, ...brandNew]};
  const c = new NikeCollector(w.d);
  await c.details();
  const ids = w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'));
  assert.deepEqual(new Set(ids), new Set(['new0', 'new1', 'new2']), 'opakovane neúplné nesmú vyžrať rezervu pre nové zápasy');
  // Po uplynutí backoffu (120 s) sa neúplný znova skúsi v samostatnej vetve
  w.t += 130;
  w.calls.length = 0;
  w.plan.detail = {nike: [['inc0', 0, 1, at + 1800, null, at - 30, 2, 0]]};
  await c.details();
  assert.equal(w.calls.length, 1, 'po uplynutí exponenciálneho backoffu sa neúplný detail znova skúsi');
  assert.equal(c.stat.incompleteRetries, 1);
}

{
  // 6) Horizon-aware cadence + Wave 0 overlap boost (overlap.mjs): štrukturálne splatné zápasy
  //    (eligible_count, 9. pole) idú podľa horizontu bez ohľadu na prekrytie; expirujúce kľúče
  //    (keys>0) = núdzový stav s podlahou plnej splatnosti; active_arb z plan.overlap má prednosť.
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 5, nike_workers: 1}});
  const at = w.t;
  w.plan.overlap = {
    nike: {
      signal_version: 1, stale: false,
      fixtures: {far_arb: {active_arb: true, bookmaker_count: 3, confidence: 'verified'}},
    },
  };
  w.plan.detail = {nike: [
    // [id, target, prior, start, keys, capture, incomplete, single_ok, eligible_keys]
    ['near_fresh', at + 40, 1, at + 1200, 0, at - 20, 0, 0, 10],   // vek 20 s, zdravé kľúče: nie je splatný
    ['far_stale', at - 100, 1, at + 36000, 6, at - 250, 0, 0, 6],  // vek 250 s, núdzové kľúče: splatný
    ['far_arb', at - 10, 1, at + 36000, 0, at - 120, 0, 0, 6],     // active_arb boost
  ]};
  const c = new NikeCollector(w.d);
  c.turn = 2; // useful slot
  const pick1 = c.nextPriority(c.rows(), at, new Set());
  assert.equal(pick1[0].id, 'far_arb', 'active_arb z overlap.mjs vyhrá nad ostatnými');
  assert.ok(c.stat.missedDeadlines >= 1, 'missed_deadlines hlásené (splatné neservisované riadky)');
  const pick2 = c.nextPriority(c.rows(), at, new Set(['far_arb']));
  assert.equal(pick2[0].id, 'far_stale', 'núdzový vzdialený predbehne čerstvý blízky (ten nie je splatný)');
  const pair = {bookmaker_count: 2, identity_provenance: 'diagnostic_candidate'};
  w.plan.overlap.nike.fixtures = {expiring: pair, rich: pair};
  const due = {prior: true, keys: 0, target: 0, start: at + 1200};
  const choice = c.nextPriority([{...due, id: 'rich', capture: at - 65, eligibleKeys: 64},
    {...due, id: 'expiring', capture: at - 86, eligibleKeys: 1}], at, new Set());
  assert.equal(choice[0].id, 'expiring', 'rovnaká priorita: blížiaca sa lehota pred vyšším výnosom');
  const pick3 = c.nextPriority(c.rows(), at, new Set(['far_arb', 'far_stale']));
  assert.notEqual(pick3 && pick3[0].id, 'near_fresh', 'čerstvý kvalifikovaný riadok sa useful lane netýka');
  // Prázdna mapa prekrytí (MATCH_STORE=0): splatný blízky zápas drží horizontovú cadence (30 s),
  // neprepne sa na pozadie 240 s.
  const snap = c.rows().map(r => [r.id, c.goalSec(r, at, {fixtures: {}, boostSet: new Set(), stale: true})]);
  assert.equal(snap.find(x => x[0] === 'near_fresh')[1], 30, 'splatný <1 h bez overeného prekrytia: cadence 30 s');
  assert.equal(snap.find(x => x[0] === 'far_stale')[1], 120, 'splatný 6–24 h bez prekrytia: cadence 120 s');
}

{
  // Gateway už rozhodol o potrebe potvrdenia po dispatchi, aj bez force_fresh.
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 5, freshness_mode: 'unified_300s'}});
  const c = new NikeCollector({...w.d, generation: 4});
  assert.equal(c.candidateTtlSec, UNIFIED_MAX_AGE, 'unified_300s nastaví TTL 300 s');
  const r1 = await c.verifyFixture({fixture_id: 'v1', force_fresh: true, deadline_at: w.t + 10});
  assert.equal(r1.ok, true); assert.equal(r1.status, 'refreshed');
  const callsBefore = w.calls.length;
  const r2 = await c.verifyFixture({fixture_id: 'v1', force_fresh: false, max_confirmed_age_sec: 15, deadline_at: w.t + 10});
  assert.equal(r2.ok, true); assert.equal(r2.status, 'refreshed');
  assert.equal(w.calls.length, callsBefore + 1);
  const reject = new NikeCollector({...w.d, upload: async () => false});
  assert.equal((await reject.verifyFixture({fixture_id: 'v1', force_fresh: true})).ok, false);
  assert.equal(reject.lastDetail.has('v1'), false);
  const missing = new NikeCollector({...w.d, upload: async () => undefined});
  assert.equal((await missing.verifyFixture({fixture_id: 'v1', force_fresh: true})).ok, false);
  assert.equal(missing.lastDetail.has('v1'), false);
  const late = new NikeCollector({...w.d, upload: async () => { w.t += 11; return true; }});
  assert.equal((await late.verifyFixture({fixture_id: 'v1', deadline_at: w.t + 10})).status, 'timeout');
  // Bežná odpoveď už prišla, čaká iba na prijatie bránou. Čas ACK nie je čas capture.
  const pending = world(() => page(1, false, 0));
  let release, captured;
  const started = new Promise(resolve => { captured = resolve; });
  const firstReceipt = new Promise(resolve => { release = resolve; });
  const captures = [];
  const race = new NikeCollector({...pending.d, upload: item => {
    captures.push(item.captured_at);
    captured();
    return captures.length === 1 ? firstReceipt : true;
  }});
  const ordinary = race.detail('s0');
  await started;
  pending.t += 2;
  const proof = race.verifyFixture({fixture_id: 's0', force_fresh: true, deadline_at: pending.t + 10});
  await new Promise(resolve => setImmediate(resolve));
  release(true);
  await ordinary;
  const verified = await proof;
  assert.equal(verified.ok, true);
  assert.equal(captures.length, 2);
  assert.ok(captures[1] > captures[0] && verified.confirmed_at === captures[1]);
  const r3 = await c.verifyFixture({fixture_id: 'v2', force_fresh: true, deadline_at: w.t - 1});
  assert.equal(r3.ok, false); assert.equal(r3.status, 'timeout');
  // Poller integrácia s mock gateway API (Wave 0 createVerifyPoller: fetch-style api(path, opts) + pollOnce())
  const reported = [];
  const poller = c.attachVerifyPoller(async (path, opts) => {
    if (path.includes('ingest-verify-result')) {
      reported.push({path, body: JSON.parse(opts.body)});
      return {ok: true, text: async () => '{"ok":true}'};
    }
    return {ok: true, text: async () => JSON.stringify({
      by_site: {nike: [3, undefined, 4].map(generation => ({
        request_id: `req-${generation}`, generation, site: 'nike', fixture_id: `v-${generation}`, force_fresh: true, deadline_at: w.t + 10,
      }))},
    })};
  });
  const res = await poller.pollOnce();
  assert.equal(res.handled, 1);
  assert.equal(reported.length, 1);
  assert.equal(reported[0].body.request_id, 'req-4');
  assert.equal(reported[0].body.generation, 4);
  assert.ok(w.calls.every(({path}) => !path.includes('v-3') && !path.includes('v-undefined')), 'stará karta nesmie míňať rozpočet na cudzie overenie');
  assert.equal(reported[0].body.ok, true);
  // Zablokovaný zdroj nikdy neposiela verify request
  w.plan.disabled = ['nike'];
  const r4 = await c.verifyFixture({fixture_id: 'v4', force_fresh: true, deadline_at: w.t + 10});
  assert.equal(r4.ok, false); assert.equal(r4.status, 'source_unavailable');
}

{
  // 8) Wave 1 tempo: centrálna konfigurácia 20/s s margin 1.0 = skutočných 20 požiadaviek/s
  //    (žiadna 1,1× rezerva). Operátorský override desired 8/s je tvrdý strop aj pre naučené tempo.
  const sim = world(path => /init-data\/portal/.test(path) ? catOf([['/futbal', 1]]) : page(0, false, 0),
    {cfg: {nike_rps: 20, bookmakers_central: {effective_ceiling_rps: 20.0, initial_rps: 20.0, technical_max_rps: 20.0,
      workers: 4, freshness_mode: 'legacy'}}});
  const col = new NikeCollector(sim.d);
  assert.equal(col.adaptive.margin, 1.0, 'centrálny režim: margin 1.0 – tempo 20/s je skutočných 20/s, nie 18,2/s');
  assert.equal(col.adaptive.hard, 20.0, 'tvrdý strop z centrálnej konfigurácie');
  // Explicitný margin centrálu rešpektuje.
  const simM = world(() => page(0, false, 0),
    {cfg: {nike_rps: 20, bookmakers_central: {effective_ceiling_rps: 20.0, initial_rps: 20.0, technical_max_rps: 20.0, margin: 1.2}}});
  assert.equal(new NikeCollector(simM.d).adaptive.margin, 1.2, 'explicitný centrálny margin platí');
  // Legacy režim (bez centrály): pôvodné správanie margin 1.1 sa nemení.
  const simL = world(() => page(0, false, 0), {cfg: {nike_rps: 5}});
  assert.equal(new NikeCollector(simL.d).adaptive.margin, 1.1, 'legacy fallback zachováva doterajšie 1.1');
  // Operátorský override nad technikou je orezaný technikou; pod technikou je tvrdý.
  const simHi = world(() => page(0, false, 0),
    {cfg: {nike_rps: 20, bookmakers_central: {effective_ceiling_rps: 25.0, initial_rps: 20.0, technical_max_rps: 20.0}}});
  assert.equal(new NikeCollector(simHi.d).adaptive.hard, 20.0, 'strop nad technikou sa oreže technikou');
  const simLo = world(() => page(0, false, 0),
    {cfg: {nike_rps: 20, bookmakers_central: {effective_ceiling_rps: 8.0, initial_rps: 4.0, technical_max_rps: 20.0}}});
  const colLo = new NikeCollector(simLo.d);
  assert.equal(colLo.adaptive.hard, 8.0, 'operátor želaný pokles pod technikou je tvrdý strop');
  assert.equal(colLo.adaptive.initial, 4.0);
  // Naučené tempo nad zníženým overrideom sa pri štarte oreže.
  const simRe = world(() => page(0, false, 0),
    {cfg: {nike_rps: 20, bookmakers_central: {effective_ceiling_rps: 6.0, initial_rps: 4.0, technical_max_rps: 20.0}},
     state: {adaptive_rate: {current: 15.0, ceiling: 18.0, backoff: 0, strikes: 0, baseline: 0, adjustments: [], lastChange: 900}}});
  const colRe = new NikeCollector(simRe.d);
  assert.equal(colRe.adaptive.current <= 6.0, true, 'znížený override oreže uložené učenie: ' + colRe.adaptive.current);
  assert.equal(colRe.adaptive.ceiling <= 6.0, true);
  // Skutočné tempo 20/s: odstup štartov je 0,05 s (margin 1.0), nie 0,055 s (1,1× rezerva).
  const simFast = world(path => /init-data\/portal/.test(path) ? catOf([['/futbal', 1]])
      : /search\/portal/.test(path) ? page(0, false, 0) : page(1, false, 0),
    {cfg: {nike_rps: 20, nike_round_sec: 10, nike_list_mode: 'date',
      bookmakers_central: {effective_ceiling_rps: 20.0, initial_rps: 20.0, technical_max_rps: 20.0, workers: 4}}});
  simFast.plan.wanted.nike = Array.from({length: 60}, (_, i) => String(9000 + i));
  const colFast = new NikeCollector(simFast.d), t0f = simFast.t;
  await colFast.run(() => simFast.t - t0f >= 30);
  const gaps = simFast.calls.slice(1).map((x, i) => x.t - simFast.calls[i].t);
  assert.ok(gaps.every(g => g >= 0.0499), 'odstup štartov 1/20 s pri plnom tempe: min ' + Math.min(...gaps).toFixed(4));
  assert.ok(gaps.some(g => g < 0.054), 'žiadna skrytá 1,1× rezerva – tempo dosahuje skutočných 20/s: ' + Math.min(...gaps).toFixed(4));
}
{
  // 9) Splatnosť (cadence) riadi obnovu: čerstvý kvalifikovaný zápas sa NEVYBERIE, kým jeho
  //    ceny nepotrebujú obnovu (vek < cieľ a žiadny kľúč neexpiruje). Starý zdroj by ho
  //    podľa skóre vybral znova hneď po minGap – tým pálil rozpočet bez novej informácie.
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 5, nike_workers: 1}});
  const at = w.t;
  w.plan.detail = {nike: [
    ['qualified_fresh', at + 40, 1, at + 36000, 0, at - 20, 0, 0],  // vek 20 s, kľúče zdravé (0 = žiadny neexpiruje)
    ['due_unmatched', at - 5, 1, at + 36000, 0, at - 250, 0, 0],     // vek 250 s > cieľ 240 s pozadia
  ]};
  const c = new NikeCollector(w.d);
  c.turn = 2;   // useful slot – nesmie padnúť na first/fair len preto, že useful nič nenašiel…
  const pick = c.nextPriority(c.rows(), at, new Set());
  assert.equal(pick[0].id, 'due_unmatched', 'splatný zápas má prednosť');
  assert.equal(pick[1], 'useful');
  const none = c.nextPriority(c.rows(), at, new Set(['due_unmatched']));
  assert.equal(none, null, 'čerstvý kvalifikovaný zápas sa neopakuje, kým je čerstvý (žiadna práca = null)');
  // …ale voľný slot vtedy patrí stále objavovaniu/pozadiu (first/fair), nie čerstvej obnove.
  w.plan.detail = {nike: [
    ['qualified_fresh', at + 40, 1, at + 36000, 0, at - 20, 0, 0],
    ['brand_new', 0, 0, at + 7200, null, 0, 0, 0],
  ]};
  const pickFirst = c.nextPriority(c.rows(), at, new Set());
  assert.equal(pickFirst[0].id, 'brand_new', 'objavovanie (first) dostane kapacitu namiesto čerstvej obnovy');
}

{
  // 10) Dôvera v expirujúce kľúče: plán ešte nevie o poslednom detaile (ingest/upload lag rádovo
  //     desiatky sekúnd v zahltení) -> r[4] je zastaralý a nesmie spôsobiť re-pick: novší detail
  //     kľúže pravdepodobne obnovil, len to plán ešte nevidí. Len čo plán detail dobehne
  //     (r[5] capture >= lastDetail), počet kľúčov platí a núdzová obnova je kandidát znova.
  //     (Krátke zahltenie pokryje aj minGap; veto je rozhodujúce pri lag > odstupu požiadaviek.)
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 5, nike_workers: 1}});
  const at = w.t;
  // Detail bežal pred 65 s (za minGap), plán ešte drží capture at-120 (pred ingestom):
  w.plan.detail = {nike: [['stale_keys', at + 40, 1, at + 36000, 6, at - 120, 0, 0, 6]]};
  const c = new NikeCollector(w.d);
  c.turn = 2;
  c.lastDetail.set('stale_keys', at - 65);
  c.attempt.set('stale_keys', at - 65);
  const vetoed = c.nextPriority(c.rows(), at, new Set());
  assert.equal(vetoed, null, 'zastaralé expirujúce kľúče (ingest lag) nesmú vyvolať re-pick: plan capture < lastDetail');
  assert.ok(c.stat.staleKeysVetoes >= 1, 'vetovanie zastaralých kľúčov sa počíta');
  // Plán dobehol (capture >= lastDetail) a kľúče stále expirujú -> núdzová obnova je kandidát.
  w.plan.detail = {nike: [['stale_keys', at + 40, 1, at + 36000, 6, at - 64.9, 0, 0, 6]]};
  const pick2 = c.nextPriority(c.rows(), at, new Set());
  assert.equal(pick2 && pick2[0].id, 'stale_keys', 'keď plán detail dobehne, počet expirujúcich kľúčov zasa platí');
}

{
  // 11) Úloha čakajúca vo fronte poolu sa v ďalšom kole nesmie vybrať znova (merané fronty > 10 s):
  //     re-pick by spálil slot dávky duplicitou, ktorú pool aj tak združí.
  const w = world(async (path, ww) => { ww.t += 0.05; return page(1, false, 0); },
    {cfg: {nike_rps: 1, nike_workers: 1}});
  const at = w.t;
  w.plan.detail = {nike: [
    ['queued_ev', at - 5, 1, at + 36000, 6, at - 250, 0, 0],
    ['free_ev', at - 5, 1, at + 36000, 5, at - 250, 0, 0],
  ]};
  const c = new NikeCollector(w.d);
  c.inflightDetails = new Set(['queued_ev']);   // odoslané, ale ešte sa nevykonáva (vo fronte)
  c.turn = 2;
  const pick = c.nextPriority(c.rows(), at, new Set());
  assert.equal(pick[0].id, 'free_ev', 'zápas čakajúci vo fronte poolu sa preskočí');
  const ids = [];
  await c.details();
  for (const x of w.calls) ids.push(new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'));
  assert.equal(ids.filter(x => x === 'queued_ev').length, 0, 'čakajúca úloha nedostane druhý slot dávky');
}

{
  // 12) Re-validácia pri exekúcii: núdzový pick (expirujúce kľúče), ktorý medzitým prehľad
  //     obnovil (kľúče už neexpirujú), sa pri vykonaní zruší – požiadavka by nič nepriniesla.
  //     Deterministicky: tempo čaká pred vykonaním a plán sa vymení počas toho čakania.
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 0.2, nike_workers: 1}});
  const at = w.t;
  w.plan.detail = {nike: [['rescued', at - 5, 1, at + 36000, 4, at - 250, 0, 0, 4]]};
  // Hook sleep PRED konštrukciou: adaptívne tempo si kopíruje `d` pri vzniku kolektora.
  let swapped = false;
  const origSleep = w.d.sleep;
  w.d.sleep = async ms => {
    if (!swapped) {
      swapped = true;
      // Kým pick čaká na tempo, nový plán ukáže, že prehľad trhy obnovil (keys 0, čerstvé capture).
      w.plan.detail = {nike: [['rescued', at + 200, 1, at + 36000, 0, at - 4, 0, 0, 4]]};
    }
    return origSleep(ms);
  };
  const c = new NikeCollector(w.d);
  c.adaptive.last = at;                 // tempo práve pustilo požiadavku -> pace čaká celý odstup
  await c.details();
  assert.equal(w.calls.filter(x => /extended/.test(x.path)).length, 0, 'zrušená núdzová obnova sa nevykoná');
  assert.ok(c.stat.recheckAborts >= 1, 'zrušenie sa počíta (recheck_aborts)');
}

{
  // 13) Zmluva troch oddelených signálov: štrukturálna splnenosť (eligible_keys) riadi horizon
  //     cadence, overené prekrytie len zrýchľuje multiplierom, diagnostické fuzzy hinty nikdy
  //     neakcelerujú a zastaraný súbor platí ako neznámy. Kandidát != overená identita.
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 5, nike_workers: 1}});
  const at = w.t;
  w.plan.overlap = {nike: {signal_version: 2, stale: false, fixtures: {
    ver2: {bookmaker_count: 2, identity_provenance: 'verified_anchor', multiplier: 0.7},
    diag: {bookmaker_count: 3, identity_provenance: 'diagnostic_high', multiplier: 1},
  }}};
  const c = new NikeCollector(w.d);
  const snap = (await import('./overlap.mjs')).overlapSnapshot(w.plan, 'nike');
  // splatný zápas (eligibleKeys 5), vek 30 s, štart o 50 min (horizont lt_1h, základ 30 s):
  const row = (id, eligible) => ({id, target: 0, prior: true, start: at + 3000, keys: 0,
    capture: at - 30, incompleteCount: 0, singleOk: false, eligibleKeys: eligible});
  assert.equal(c.goalSec(row('ver2', 5), at, snap), 21, 'overené 2-knihové prekrytie: 30 × 0.7 = 21 s');
  assert.equal(c.goalSec(row('diag', 5), at, snap), 30, 'diagnostický hint: horizont áno, žiadne zrýchlenie');
  assert.equal(c.goalSec(row('plain', 5), at, snap), 240, 'samostatný zápas je pozadie');
  assert.equal(c.goalSec(row('nokeys', 0), at, snap), 240, 'bez použiteľných kľúčov: pozadie 240 s');
  assert.equal(c.nextPriority([{...row('plain', 5), capture: at - 600}, row('diag', 5)], at)[0].id, 'diag');
  // Zastaraný súbor: multiplier sa vypne (overlapFactor), cadence zostane horizontová.
  const staleSnap = {signalVersion: 2, stale: true, fixtures: snap.fixtures, boostSet: new Set()};
  assert.equal(c.goalSec(row('ver2', 5), at, staleSnap), 30, 'zastarané overené prekrytie: bez zrýchlenia, ale horizont drží');
  // Živý explicitný boost nesmie závisieť od čerstvosti súbora (plan.boost ide živo z brány).
  const boostSnap = {signalVersion: 0, stale: true, fixtures: {}, boostSet: new Set(['ver2'])};
  assert.equal(c.goalSec(row('ver2', 5), at, boostSnap), 15, 'živý boost: 30 × 0.35, podlaha 15 s aj pri stale súbore');
  // Priorita: overené prekrytie je splatné skôr (21 s) než neoverené rovnako splatné (30 s);
  // keys-null (prvý detail) nesmie vyhrať useful lane pred známymi splatnými splatnými riadkami.
  w.plan.detail = {nike: [
    ['ver2', 0, 1, at + 3000, 0, at - 25, 0, 0, 5],
    ['plain', 0, 1, at + 3000, 0, at - 25, 0, 0, 5],
    ['brand_new', 0, 0, at + 3000, null, 0, 0, 0],
  ]};
  c.turn = 2;
  const pick = c.nextPriority(c.rows(), at, new Set());
  assert.equal(pick && pick[0].id, 'ver2', 'overené prekrytie je splatné skôr (kratšia cadence) a vyhrá useful');
  assert.equal(pick[1], 'useful');
}

{
  // 14) Hladovanie pri trvalom dopyte: useful backlog (splatné splatné riadky) nesmie navždy
  //     vytlačiť pozadie. Každá piata požiadavka patrí najstaršiemu splatnému pozadiu (fair):
  //     plne vypršané aj splatné opakovane neúplné sa obslúžia; nové zápasy držia svoj slot.
  const w = world(() => page(1, false, 0), {cfg: {nike_rps: 5, nike_workers: 1}});
  const at = w.t;
  // neúplné: keys null, incomplete 2 -> backoff 120 s; capture 0 -> ageOf len z attempt
  const incomplete = Array.from({length: 8}, (_, i) => [`inc${i}`, 0, 1, at + 1800 + i, null, 0, 2, 0]);
  const expired = Array.from({length: 8}, (_, i) => [`exp${i}`, 0, 1, at + 7200 + i, 0, at - 400 - i, 0, 0, 0]);
  const freshNew = Array.from({length: 6}, (_, i) => [`new${i}`, 0, 0, at + 5400 + i, null, 0, 0, 0]);
  const usefulRows = Array.from({length: 120}, (_, i) => [`use${i}`, 0, 1, at + 3600 + i, 5, at - 500 - i, 0, 0, 5]);
  w.plan.detail = {nike: [...usefulRows, ...incomplete, ...expired, ...freshNew]};
  const c = new NikeCollector(w.d);
  // Trvalý dopyt: 10 kol; plán sa medzitým nemení (ingest v teste nebeží) – práve vtedy hrozí hladovanie.
  for (let round = 0; round < 10; round++) await c.details();
  const ids = w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'));
  const servedInc = new Set(ids.filter(x => x.startsWith('inc')));
  const servedExp = new Set(ids.filter(x => x.startsWith('exp')));
  const servedNew = new Set(ids.filter(x => x.startsWith('new')));
  assert.equal(servedNew.size, 6, 'všetky naozaj nové zápasy dostali svoj first slot: ' + [...servedNew]);
  assert.ok(servedExp.size >= 4, 'plne vypršané pozadie sa obslúži cez fair slot: ' + servedExp.size);
  assert.ok(servedInc.size >= 2, 'splatné opakovane neúplné sa obslúžia cez fair slot: ' + [...servedInc]);
  assert.ok(c.stat.incompleteRetries >= 1, 'obslúženie neúplného sa počíta');
  // neúplné sa nehladujú navzájom: backoff neobslúži ten istý zápas dvakrát za sebou bez pauzy
  const incIdx = ids.map((x, i) => x.startsWith('inc') ? i : -1).filter(i => i >= 0);
  assert.ok(new Set(incIdx.map(i => ids[i])).size === servedInc.size, 'neúplný zápas sa v rámci backoffu nezdvojuje');
}

{
  // 15) Aktivácia workerov: konfigurácia je TVRDÝ strop, nie pevná veľkosť. Pri nízkom tempe beží
  //     jedna slučka (fronta nerastie, queue wait ~0); pri vysokom tempe sa využije kapacita.
  //     Pool sa nevymieňa za behu – deduplikácia zdieľaných `detail:` kľúcov zostáva jednotná.
  {
    // nízke tempo 0.75/s (produkčný stav): aktivácia 1 aj pri configuredWorkers 8
    let maxQueued = 0, c = null;
    const w = world(async (path, ww) => {
      if (c?.workerPool) maxQueued = Math.max(maxQueued, c.workerPool.status().queued);
      ww.t += 0.05; return page(1, false, 0);
    }, {cfg: {nike_rps: 0.75, nike_workers: 8}});
    const at = w.t;
    w.plan.detail = {nike: Array.from({length: 20}, (_, i) => [`lo${i}`, 0, 1, at + 3600 + i, 5, at - 500 - i, 0, 0, 5])};
    c = new NikeCollector(w.d);
    assert.equal(c.workerCap(), 8, 'konfigurovaný strop je 8');
    assert.equal(c.detailWorkers(), 1, 'aktivácia pri 0.75 req/s × ~25 ms RTT je 1 worker');
    await c.details();
    assert.equal(c.workerPool.status().worker_limit, 8, 'pool drží tvrdý strop (kapacita), nie aktiváciu');
    assert.ok(maxQueued <= 1, 'fronta pri aktivácii 1 nerastie: max ' + maxQueued);
    assert.equal(c.state().worker_activation, 1, 'worker_activation v state() ukazuje aktiváciu, nie strop');
    assert.equal(w.calls.length, 20, 'všetky splatné riadky sa vykonajú aj pri aktivácii 1');
    assert.equal(new Set(w.calls.map(x => new URL(x.path, NIKE_ORIGIN).searchParams.get('sportEventId'))).size, 20,
      'žiadny duplicitný fetch (dedup zostáva)');
  }
  {
    // vysoké tempo 8/s × 200 ms RTT: aktivácia využije viac workerov, ale nie viac než strop 4
    let inFlight = 0, maxInFlight = 0;
    const w = world(async (path, ww) => {
      inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise(r => setImmediate(() => { ww.t += 0.2; r(); }));
      inFlight--;
      return page(1, false, 0);
    }, {cfg: {nike_rps: 8, nike_workers: 4}});
    const at = w.t;
    w.plan.detail = {nike: Array.from({length: 24}, (_, i) => [`hi${i}`, 0, 1, at + 3600 + i, 5, at - 500 - i, 0, 0, 5])};
    const c = new NikeCollector(w.d);
    c.recordRtt(0.2);
    assert.equal(c.detailWorkers(), 4, 'aktivácia pri 8 req/s využije plný nakonfigurovaný strop 4 (bez priškrtenia ewmaRtt)');
    const pool1 = c.ensurePool();
    await c.details();
    assert.equal(c.ensurePool(), pool1, 'pool sa za behu nevymieňa (dedup priestor kľúčov zostáva)');
    assert.ok(maxInFlight >= 2 && maxInFlight <= 4, `súbežnosť ${maxInFlight} v rámci aktivácie a stropu`);
    // deduplikácia zdieľaného kľúča počas čakania: verify a priorita pre ten istý zápas = jedna požiadavka
    const before = w.calls.length;
    c.inflightDetails.clear();
    w.plan.detail = {nike: [['dup1', 0, 1, at + 3600, 5, at - 500, 0, 0, 5]]};
    const verify = c.verifyFixture({fixture_id: 'dup1', force_fresh: true, deadline_at: w.t + 30});
    const detail = c.detail('dup1');
    await Promise.all([verify, detail]);
    const dupCalls = w.calls.length - before;
    assert.equal(dupCalls <= 1, true, 'rovnaké ID cez verify aj prioritu = najviac jedna sieťová požiadavka: ' + dupCalls);
  }
}
// Regresia: trimNike a nextPriority pri null/nepoľových prvkoch a zmiešaných dĺžkach riadkov plánu nesmú spadnúť ani produkovať NaN.
{
  const trimmed = trimNike({
    markets: [null, {marketId: 1, name: 123}, {marketId: 2, name: 'Zápas'}],
    sportEvents: 'bad',
    bets: [null, {marketId: 2, betId: 'b1'}],
  });
  assert.deepEqual(trimmed.sportEvents, []);
  assert.equal(trimmed.markets.length, 1);
  assert.equal(trimmed.bets.length, 1);
  const w = world(() => ({sportEvents: [], markets: [], bets: []}));
  w.plan.detail = {nike: [['101', w.t - 10, 1, w.t + 3600, 3, w.t - 200, 0, 0, 5], ['102', w.t - 10, 1]]};
  const c = new NikeCollector(w.d);
  const rows = c.rows();
  assert.equal(rows[1].capture, 0, 'krátky riadok pri zmiešanom pláne musí mať konečné capture');
  assert.ok(c.nextPriority(rows, w.t, new Set()) !== null);
}

// -----------------------------------------------------------------------------------------------
// R19 Fleet coverage: 8-worker odomknutie (bez ewmaRtt clampu na 2), asynchrónny bulk detail vs
// synchrónny verify receipt ({waitForReceipt: true}), a bez 1 s spánku pri zostávajúcej splatnej práci.
{
  // 1) Produkčné parametre: nike_rps=8.35, nike_workers=8, nízke HTTP ewmaRtt=11 ms -> plných 8 workerov!
  let inFlight = 0, maxInFlight = 0;
  const uploadOpts = [];
  const w = world(async (path, ww) => {
    inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise(r => setImmediate(() => { ww.t += 0.05; r(); }));
    inFlight--;
    return page(1, false, 0);
  }, {cfg: {nike_rps: 8.35, nike_hard_max_rps: 20, nike_workers: 8}});
  // Asynchrónny produkčný upload pre bežný detail vracia undefined (nie true) a bez waitForReceipt.
  w.d.upload = async (item, opts) => {
    w.sent.push(item);
    uploadOpts.push({url: item.url, opts});
    return opts?.waitForReceipt ? true : undefined;
  };
  const at = w.t;
  w.plan.detail = {nike: Array.from({length: 32}, (_, i) => [`prod${i}`, at - 100, 1, at + 1800 + i, 5, at - 200, 0, 0, 5])};
  const c = new NikeCollector({...w.d, networkPaced: true});
  c.ewmaRtt = 0.011;
  assert.equal(c.detailWorkers(), 8, 'produkčné 8.35 req/s + workers=8 + 11 ms RTT musí odomknúť všetkých 8 workerov');
  await c.details();
  assert.equal(c.stat.details, 32, 'asynchrónny bulk detail (upload vracia undefined) sa normálne započíta');
  assert.ok(maxInFlight >= 4 && maxInFlight <= 8, `paralelných workerov: ${maxInFlight} (strop 8)`);
  const bulkUploads = uploadOpts.filter(x => x.url.includes('/boxes/extended/sport-event-id?'));
  assert.equal(bulkUploads.length, 32);
  assert.ok(bulkUploads.every(x => !x.opts?.waitForReceipt), 'bežné bulk detaily nesmú čakať na waitForReceipt');

  // Verify cesta MUSÍ poslať {waitForReceipt: true} a vyžadovať potvrdenie true.
  uploadOpts.length = 0;
  const vr = await c.verifyFixture({fixture_id: 'ver99', force_fresh: true, deadline_at: w.t + 10});
  assert.equal(vr.ok, true);
  assert.equal(uploadOpts.length, 1);
  assert.deepEqual(uploadOpts[0].opts, {waitForReceipt: true}, 'verifyFixture musí vyžiadať synchrónny receipt');

  // Verify pri súbežnom bežnom detaile (ešte pred uploadom) povýši upload na {waitForReceipt: true}.
  let releaseFetch;
  const fetchGate = new Promise(r => { releaseFetch = r; });
  const wRace = world(async () => { await fetchGate; return page(1, false, 0); }, {cfg: {nike_rps: 8, nike_workers: 4}});
  const raceOpts = [];
  wRace.d.upload = async (item, opts) => { raceOpts.push(opts); wRace.sent.push(item); return opts?.waitForReceipt ? true : undefined; };
  const cRace = new NikeCollector({...wRace.d, networkPaced: true});
  const pBulk = cRace.detail('shared1');
  await new Promise(r => setImmediate(r));
  const pVerify = cRace.verifyFixture({fixture_id: 'shared1', force_fresh: true, deadline_at: wRace.t + 10});
  await new Promise(r => setImmediate(r));
  releaseFetch();
  const [bRes, vRes] = await Promise.all([pBulk, pVerify]);
  assert.ok(bRes && vRes.ok, 'zdieľaný let povýšený na receipt uspokojí oba');
  assert.equal(wRace.calls.length, 1, 'deduplikácia drží jedinú HTTP požiadavku');
  assert.deepEqual(raceOpts, [{waitForReceipt: true}], 'povýšený upload nesie waitForReceipt: true');

  // 2) runRounds(): čiastočne zlyhaná dávka (< batch úspechov) so zostávajúcou splatnou prácou nesmie spať 1 s;
  //    keď už práca neostáva, spí 1 s; keď zlyhá celá dávka (0 úspechov), tiež spí 1 s (žiadny spin).
  const wPartial = world((path, ww) => {
    ww.t += 0.05;
    if (/sportEventId=fail0/.test(path)) return 404;
    return page(1, false, 0);
  }, {cfg: {nike_rps: 20, nike_workers: 4}});
  const cPartial = new NikeCollector({...wPartial.d, networkPaced: true});
  cPartial.listAt = wPartial.t;
  wPartial.plan.detail = {nike: [
    ['fail0', 0, 1, wPartial.t + 3600, 5, wPartial.t - 400, 0, 0, 5],
    ...Array.from({length: cPartial.batch + 1}, (_, i) => [`ok${i}`, 0, 1, wPartial.t + 3600, 5, wPartial.t - 400, 0, 0, 5]),
  ]};
  await cPartial.run(() => cPartial.stat.rounds >= 2);
  // Kolo 1 spravilo 59 úspechov (< batch=60 kvôli fail0), ostali ok59..ok60 -> kolo 2 bez 1 s pauzy!
  assert.equal(wPartial.calls.length, cPartial.batch + 2);
  assert.ok(wPartial.calls[cPartial.batch].t - wPartial.calls[cPartial.batch - 1].t < 0.2,
    'čiastočne zlyhaná dávka s ostávajúcou splatnou prácou nesmie spať 1 s');
}

// -----------------------------------------------------------------------------------------------
// R20 Overdue Queue Drain: cadence pressure(), gt_24h=180s, TTL-aligned workload().overdue,
// stale-keys veto expiry (90 s), async lists() bez bariéry detailov, central ramp window override.
{
  // 1) pressure() reaguje na cadence dlh aj keď refresh_due == 0; čerstvý plán drží pressure == false;
  //    centrálny režim ignoruje legacy nike_rate_window_sec=900 z prematch.json.
  const w = world(() => page(1, false, 0), {cfg: {
    freshness_mode: 'unified_300s', nike_rate_window_sec: 900,
    bookmakers_central: {effective_ceiling_rps: 20.0, initial_rps: 8.0, technical_max_rps: 20.0, workers: 8, freshness_mode: 'unified_300s'},
  }});
  const at = w.t;
  w.plan.refresh_due = {nike: 0}; w.plan.overdue = {nike: 0}; w.plan.pending = {nike: 0};
  w.plan.detail = {nike: [['due_1_6h', at - 35, 1, at + 7200, 0, at - 95, 0, 0, 8]]};
  const c = new NikeCollector(w.d);
  assert.equal(c.adaptive.windowSec, 180, 'centrálny režim ignoruje legacy nike_rate_window_sec=900');
  // Explicitný adaptive_window_sec z bookmaker-config.mjs má prednosť pred predvolenými 180 s.
  const wWin = world(() => page(1, false, 0), {cfg: {
    nike_rate_window_sec: 900,
    bookmakers_central: {effective_ceiling_rps: 20.0, initial_rps: 8.0, technical_max_rps: 20.0, adaptive_window_sec: 300},
  }});
  assert.equal(new NikeCollector(wWin.d).adaptive.windowSec, 300, 'central.adaptive_window_sec=300 prepíše predvolených 180 s');
  assert.equal(c.pressure(), true, 'cadence dlh (age 95 s > goal 60 s) zapne pressure aj pri refresh_due=0');
  c.nextPriority(c.rows(), at, new Set());
  assert.equal(c.stat.missedDeadlines, 1);
  assert.equal(c.pressure(), true);

  // Vyprázdnený plán po kole s missedDeadlines > 0 nesmie držať pressure zaseknuté na true.
  w.plan.detail = {nike: []};
  await c.details();
  assert.equal(c.stat.missedDeadlines, 0, 'prázdny plán vynuluje zastarané missedDeadlines');
  assert.equal(c.pressure(), false, 'prázdny plán uvoľní pressure na false');
  c.stat.missedDeadlines = 7;
  assert.equal(c.pressure(), false, 'aj bez volania details() prázdny plán vynuluje missedDeadlines');
  assert.equal(c.stat.missedDeadlines, 0);

  // Čerstvý riadok vrátane spareDue kandidáta nesmie držať pressure=true (zbytočný ramp).
  w.plan.overlap = {nike: {stale: false, fixtures: {fresh_arb: {active_arb: true, compatible_market_families: 2}}}};
  w.plan.detail = {nike: [['fresh_arb', at + 20, 1, at + 1800, 0, at - 10, 0, 0, 8]]};
  c.nextPriority(c.rows(), at, new Set());
  assert.equal(c.stat.missedDeadlines, 0);
  assert.equal(c.pressure(), false, 'čerstvý plán (ani spareDue) nesmie vytvárať falošný tlak');

  // Pending first-detail pri refresh_due=0 zapne pressure.
  w.plan.pending = {nike: 5};
  assert.equal(c.pressure(), true, 'čakajúce prvé detaily pri refresh_due=0 zapnú pressure');

  // 429 fail-closed zostáva prísny aj s novým oknom.
  const w429 = world(() => 429, {cfg: {
    freshness_mode: 'unified_300s',
    bookmakers_central: {effective_ceiling_rps: 20.0, initial_rps: 10.0, technical_max_rps: 20.0, workers: 8, freshness_mode: 'unified_300s'},
  }});
  const c429 = new NikeCollector(w429.d);
  assert.equal(await c429.get(detailPath('x1')), null);
  assert.equal(c429.blocked(), true, '429 okamžite fail-closed zastaví zber');
  assert.ok(c429.rate < 10.0, '429 zníži tempo');
}

{
  // 2) gt_24h=180 s parita s freshness.py + near-expiry urgency (4× od 80 % TTL) + 1 500-fixture drain sim.
  const w = world(() => page(1, false, 0), {cfg: {freshness_mode: 'unified_300s', nike_rps: 18, nike_workers: 8}});
  const at = w.t;
  const c = new NikeCollector(w.d);
  const snap = {stale: false, fixtures: Object.fromEntries([... 'abcd'].map(id =>
    [id, {bookmaker_count: 2, identity_provenance: 'diagnostic_candidate'}])), boostSet: new Set()};
  const mkRow = (id, startOff, age, eligible) => ({id, target: 0, prior: true, start: at + startOff, keys: 0,
    capture: at - age, incompleteCount: 0, singleOk: false, eligibleKeys: eligible});
  assert.equal(c.goalSec(mkRow('a', 1800, 40, 5), at, snap), 30);
  assert.equal(c.goalSec(mkRow('b', 7200, 70, 5), at, snap), 60);
  assert.equal(c.goalSec(mkRow('c', 43200, 130, 5), at, snap), 120);
  assert.equal(c.goalSec(mkRow('d', 120000, 190, 5), at, snap), 180, 'gt_24h má cieľ 180 s (parita s freshness.py)');
  assert.equal(c.goalSec(mkRow('e', 1800, 250, 0), at, snap), 240);
  assert.equal(c.goalSec(mkRow('solo', 1800, 40, 5), at, snap), 240);

  // Near-expiry (age 250 s >= 80 % z 300 s TTL) dostane 4× urgency boost pred bohatým 130 s riadkom.
  w.plan.detail = {nike: [
    ['near_exp', at - 70, 1, at + 120000, 0, at - 250, 0, 0, 1],
    ['rich_mid', at - 10, 1, at + 43200, 0, at - 130, 0, 0, 50],
  ]};
  c.turn = 2;
  assert.equal(c.nextPriority(c.rows(), at, new Set())[0].id, 'near_exp',
    'zápas na >=80 % TTL sa zachráni pred expiráciou');

  // 1 500 zmiešaných zápasov pri 18 rps: po 240 s simulácie medián veku <65 s, <1h čerstvé a overdue == 0.
  const sim = world((path, ww) => {
    const id = /sportEventId=([^&]+)/.exec(path)?.[1];
    if (id && captures.has(id)) captures.set(id, ww.t);
    return page(1, false, 0);
  }, {cfg: {freshness_mode: 'unified_300s', nike_rps: 18, nike_workers: 8, nike_list_interval_sec: 1e9,
    bookmakers_central: {effective_ceiling_rps: 18.0, initial_rps: 18.0, technical_max_rps: 20.0, workers: 8, freshness_mode: 'unified_300s'}}});
  const t0 = sim.t;
  const specs = [
    ...Array.from({length: 50}, (_, i) => [`lt1_${i}`, 1800 + i * 20, 6]),
    ...Array.from({length: 200}, (_, i) => [`h16_${i}`, 7200 + i * 50, 6]),
    ...Array.from({length: 350}, (_, i) => [`h624_${i}`, 43200 + i * 80, 6]),
    ...Array.from({length: 550}, (_, i) => [`gt24_${i}`, 120000 + i * 80, 6]),
    ...Array.from({length: 350}, (_, i) => [`bg_${i}`, 120000 + i * 80, 0]),
  ];
  const captures = new Map(specs.map(([id], idx) => [id, t0 - 150 - (idx % 140)]));
  const rebuildPlan = () => {
    sim.plan.at = sim.t;
    sim.plan.refresh_due = {nike: 0};
    sim.plan.overdue = {nike: 0};
    sim.plan.pending = {nike: 0};
    sim.plan.detail = {nike: specs.map(([id, off, elig]) => {
      const cap = captures.get(id);
      const expiring = sim.t - cap >= 285 ? elig : 0;
      return [id, cap + 60, 1, t0 + off, expiring, cap, 0, 0, elig];
    })};
  };
  rebuildPlan();
  const col = new NikeCollector(sim.d);
  col.listAt = sim.t;
  let step = 0;
  while (sim.t - t0 < 240 && step++ < 200) {
    rebuildPlan();
    await col.details();
    if (!col.hasDueWork()) sim.t += 1;
  }
  rebuildPlan();
  const wl = col.workload();
  assert.ok(Object.keys(wl).length <= 16 && Object.values(wl).every(v => typeof v === 'number'));
  assert.equal(wl.overdue, 0, 'po odvodnení 1 500 zápasov pri 18 rps musí byť overdue == 0: ' + JSON.stringify(wl));
  const ages = specs.map(([id]) => sim.t - captures.get(id)).sort((a, b) => a - b);
  const eligAges = specs.filter(([, , elig]) => elig > 0).map(([id]) => sim.t - captures.get(id)).sort((a, b) => a - b);
  const lt1Ages = specs.filter(([id]) => id.startsWith('lt1_')).map(([id]) => sim.t - captures.get(id)).sort((a, b) => a - b);
  const p50 = ages[Math.floor(ages.length * 0.5)];
  const eligP50 = eligAges[Math.floor(eligAges.length * 0.5)];
  const lt1P95 = lt1Ages[Math.floor(lt1Ages.length * 0.95)];
  assert.ok(eligP50 <= 62, `medián veku použiteľných zápasov musí klesnúť pod 62 s (bol ${eligP50.toFixed(1)} s)`);
  assert.ok(p50 <= 75, `celkový medián veku 1 500 zápasov musí ostať <=75 s (bol ${p50.toFixed(1)} s)`);
  assert.ok(lt1P95 <= 45, `<1h p95 musí ostať čerstvé <=45 s (bolo ${lt1P95.toFixed(1)} s)`);
}

{
  // 3) unified_300s workload().overdue úprimnosť + plan-cache lag + 90 s veto expirácia zahodeného uploadu.
  const w = world(() => page(1, false, 0), {cfg: {freshness_mode: 'unified_300s', nike_rps: 10, nike_workers: 4}});
  const at = w.t;
  w.plan.detail = {nike: [
    ['bg_ok', at - 80, 1, at + 120000, 0, at - 200, 0, 0, 0],          // unmatched_bg 200 s (<300 TTL): NIE overdue
    ['far_ok', at - 20, 1, at + 120000, 0, at - 200, 0, 0, 6],         // >24h 200 s (<300 TTL): due, NIE overdue
    ['single_ok', at + 300, 1, at + 3600, 0, at - 250, 0, 1, 1],       // 1-trhový potvrdený zoznamom: preskočený
    ['near_late', at - 65, 1, at + 1800, 0, at - 95, 0, 0, 6],         // <1h 95 s (>=90 s): OVERDUE
    ['mid_late', at - 65, 1, at + 7200, 0, at - 125, 0, 0, 6],         // 1-6h 125 s (>=120 s): OVERDUE
    ['ttl_exp', at - 200, 1, at + 120000, 6, at - 310, 0, 0, 6],       // >=300 s TTL: OVERDUE
    ['lag_ok', at - 200, 1, at + 120000, 6, at - 310, 0, 0, 6],        // čerstvo obnovené pred 15 s (plan lag): NIE overdue
    ['dropped_up', at - 200, 1, at + 120000, 6, at - 310, 0, 0, 6],    // obnovené pred 95 s, brána ho nevidí (zahodený upload): OVERDUE + záchrana!
  ]};
  const c = new NikeCollector(w.d);
  c.lastDetail.set('lag_ok', at - 15);
  c.attempt.set('lag_ok', at - 15);
  c.lastDetail.set('dropped_up', at - 95);
  c.attempt.set('dropped_up', at - 95);
  const wl = c.workload();
  assert.equal(wl.overdue, 4, 'overdue = near_late + mid_late + ttl_exp + dropped_up (nie bg_ok/far_ok/single_ok/lag_ok): ' + JSON.stringify(wl));
  assert.equal(c.keysTrusted(c.rows().find(r => r.id === 'lag_ok'), at), false, '15 s lag ostáva vetovaný');
  assert.equal(c.keysTrusted(c.rows().find(r => r.id === 'dropped_up'), at), true, 'po 90 s bez potvrdenia bránou veto vyprší');
  // Čerstvý detail vnútri minGap (15 s) nesmie umelo nafukovať staleKeysVetoes.
  c.stat.staleKeysVetoes = 0;
  w.plan.detail = {nike: [['lag_ok', at - 200, 1, at + 120000, 6, at - 310, 0, 0, 6]]};
  c.nextPriority(c.rows(), at, new Set());
  assert.equal(c.stat.staleKeysVetoes, 0, 'čerstvý detail vnútri minGap nezvyšuje staleKeysVetoes');
}

{
  // 4) Pomalý lists() v runRounds() neblokuje detailové workery na bariére kola a pri stop() čisto dobehne.
  let releaseListPage;
  let listEntered = false;
  const listGate = new Promise(r => { releaseListPage = r; });
  const w = world(async (path, ww) => {
    if (/init-data\/portal/.test(path)) return catOf([['/futbal', 1]]);
    if (/search\/portal/.test(path)) {
      listEntered = true;
      await listGate;
      return page(0, false, 0);
    }
    ww.t += 0.02;
    return page(1, false, 0);
  }, {cfg: {freshness_mode: 'unified_300s', nike_rps: 20, nike_workers: 4, nike_list_mode: 'optimized', nike_list_interval_sec: 60}});
  w.plan.detail = {nike: Array.from({length: 10}, (_, i) => [`det${i}`, w.t - 100, 1, w.t + 1800, 5, w.t - 200, 0, 0, 5])};
  const c = new NikeCollector({...w.d, networkPaced: true});
  let stopNow = false;
  const runP = c.run(() => stopNow);
  // Počkaj kým detaily dokončia aspoň 10 volaní, kým lists() stále čaká na listGate!
  for (let i = 0; i < 40 && c.stat.details < 10; i++) await new Promise(r => setImmediate(r));
  assert.equal(listEntered, true, 'lists() beží na pozadí');
  assert.equal(c.stat.details, 10, 'detailové workery dokončili celú dávku bez čakania na pomalé lists()');
  stopNow = true;
  releaseListPage();
  assert.equal(await runP, 'stopped');
  assert.equal(c.listsPromise, null, 'po skončení run() nezostáva visiaci listsPromise');
  assert.ok(c.stat.lists >= 1, 'lists() čisto dobehlo pri ukončení');
}

{
  // 5) AG-REVIEW P1-3: multi-menu asyncLists sa okamžite zastaví pri stopped() (displaced generation /
  //    ledger.incomplete / tab failure) aj bez disposed=true a bez blocked() – najviac 1 rozbehnutá strana
  //    dobehne, 0 nových strán po stopNow=true, stat.cut ostáva 0 (žiadny falošný date fallback).
  const manyMenus = catOf(Array.from({length: 12}, (_, i) => ['/sport' + i, i + 1]));
  let releaseFirstPage;
  let listCalls = 0;
  const firstPageGate = new Promise(r => { releaseFirstPage = r; });
  const w = world(async (path, ww) => {
    if (/init-data\/portal/.test(path)) return manyMenus;
    if (/search\/portal/.test(path)) {
      listCalls++;
      if (listCalls === 1) await firstPageGate;
      return page(0, false, 0);
    }
    ww.t += 0.02;
    return page(1, false, 0);
  }, {cfg: {freshness_mode: 'unified_300s', nike_rps: 20, nike_workers: 4, nike_list_mode: 'optimized', nike_list_interval_sec: 60}});
  w.plan.detail = {nike: Array.from({length: 6}, (_, i) => [`d${i}`, w.t - 100, 1, w.t + 1800, 5, w.t - 200, 0, 0, 5])};
  const c = new NikeCollector({...w.d, networkPaced: true});
  let stopNow = false;
  const runP = c.run(() => stopNow);
  for (let i = 0; i < 40 && listCalls < 1; i++) await new Promise(r => setImmediate(r));
  assert.equal(listCalls, 1, 'prvá strana z 12-menu prechodu je práve rozbehnutá');
  assert.equal(c.blocked(), false);
  assert.ok(!c.disposed);
  // Simuluj stratu generácie / ledger.incomplete: iba stopped() prejde na true (disposed=false, blocked=false).
  stopNow = true;
  releaseFirstPage();
  assert.equal(await runP, 'stopped');
  assert.equal(listCalls, 1, 'po stopNow=true nesmie odštartovať žiadna nová strana zoznamu (<=1 rozbehnutá dobehla)');
  assert.equal(c.stat.cut, 0, 'čisté zastavenie pri stopped() nesmie inkrementovať stat.cut');
  assert.equal(c.dateFallbackUntil.size, 0, 'čisté zastavenie nesmie spustiť falošný date fallback');
  assert.equal(c.listsPromise, null);
  assert.equal(c._stopping, false);
  assert.equal(c._stopped, null);

  // stopped() počas rozbehnutého catalogue(): 0 strán zoznamu po dokončení katalógu.
  let releaseCat;
  const catGate = new Promise(r => { releaseCat = r; });
  let catEntered = false, listAfterCat = 0;
  const wCat = world(async (path) => {
    if (/init-data\/portal/.test(path)) { catEntered = true; await catGate; return manyMenus; }
    if (/search\/portal/.test(path)) { listAfterCat++; return page(0, false, 0); }
    return page(1, false, 0);
  }, {cfg: {freshness_mode: 'unified_300s', nike_rps: 20, nike_workers: 4, nike_list_mode: 'optimized'}});
  const cCat = new NikeCollector({...wCat.d, networkPaced: true});
  let stopCat = false;
  const runCat = cCat.run(() => stopCat);
  for (let i = 0; i < 40 && !catEntered; i++) await new Promise(r => setImmediate(r));
  assert.equal(catEntered, true);
  stopCat = true;
  releaseCat();
  assert.equal(await runCat, 'stopped');
  assert.equal(listAfterCat, 0, 'po stopped() počas catalogue() nesmie odštartovať žiadna strana zoznamu');
  assert.equal(cCat.listsPromise, null);
}

// -----------------------------------------------------------------------------------------------
// #102 Prázdne detaily: jeden naozaj prázdny zápas (raw_empty) nesmie vyžrať dávku detailov, ale
// jeho okno (EMPTY_PROBE_SEC = REFRESH_SEC/2 = 30 s) nesmie potlačiť skutočné kurzy: po štyroch
// prázdnych odpovediach musia nové kurzy odísť do brány najneskôr do 30 s aj bez zmeny plánu.
{
  const EMPTY = {sportEvents: [], markets: [], bets: []};
  const payload = id => ({sportEvents: [{sportEventId: id}], markets: [{marketId: 1, name: 'Zápas'}],
    bets: [{betId: 1, marketId: 1, sportEventId: id}]});
  const PH = '990001';
  const detailOf = path => /extended\/sport-event-id/.test(path)
    ? new URL(path, 'https://www.nike.sk').searchParams.get('sportEventId') : null;
  const callsOf = (w, id) => w.calls.filter(c => detailOf(c.path) === id);
  const missing = id => [id, 0, 0, null, null, 0, 0, 0, 0];
  const cd = c => c.state().empty_cooldowns;
  // (a) Ohraničené okno + parita skutočných kurzov: 3 zápasy s kurzami, 30 kôl × 10 s.
  const runWindow = async withPhantom => {
    const w = world(path => detailOf(path) === PH ? EMPTY : payload(detailOf(path) || '0'),
      {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    const real = ['42', '43', '44'];
    w.plan.detail = {nike: [...(withPhantom ? [missing(PH)] : []),
      ...real.map(id => [id, w.t - 300, 1, w.t + 1800, 2, w.t - 300, 0, 0, 2])]};
    let mid = null;
    for (let i = 0; i < 30; i++) { await c.details(); if (i === 0) mid = c.state().empty_cooldowns; w.t += 10; }
    return {w, c, real, mid};
  };
  const red = await runWindow(true), control = await runWindow(false);
  const phantom = callsOf(red.w, PH).length;
  assert.ok(phantom <= 12, `prázdny detail sa za 300 s žiadal ${phantom}× (max 12)`);
  assert.ok(phantom >= 5, `prázdny detail sa za 300 s žiadal len ${phantom}× – potlačenie skutočných obnov`);
  assert.equal(callsOf(control.w, PH).length, 0, 'kontrola bez prázdneho zápasu nesmie žiadať PH');
  for (const id of red.real) {
    const a = callsOf(red.w, id), b = callsOf(control.w, id);
    assert.equal(a.length, b.length, `obnovy kurzov ${id} sa nesmú zmeniť prázdnym zápasom (${a.length} vs ${b.length})`);
    assert.ok(a.length >= 8, `kurzy ${id} sa musia obnovovať ďalej (${a.length} za 300 s)`);
    assert.ok(a.every((x, i) => i === 0 || x.t - a[i - 1].t <= 61), `medzera obnov ${id} nesmie presiahnuť cieľ`);
    assert.ok(phantom <= b.length, 'prázdny zápas sa nesmie skúšať častejšie než reálna obnova');
  }
  assert.ok(red.mid?.active === 1 && red.mid?.tracked === 1, 'snímka okna nevidí držaný zápas');
  assert.equal(cd(red.c).probe_sec, 30, 'okno musí byť polovica bežnej obnovy (30 s)');
  assert.ok(red.c.stat.emptyCooldowns >= 5 && red.c.stat.emptyCooldownSkips > 0, 'chýba telemetria okna');
  assert.equal(cd(control.c).tracked, 0, 'bez prázdneho detailu nesmie vzniknúť žiadne okno');
  assert.equal(control.c.stat.emptyCooldownSkips, 0, 'bez prázdneho detailu sa nesmie nič preskočiť');
  assert.ok(!JSON.stringify(red.c.state()).includes('empty_details'), 'okno nepatrí do snímky empty_details');

  // (b) Okno je pevné: žiadna eskalácia, najviac 30 s medzi pokusmi (1000 s).
  {
    const w = world(path => detailOf(path) === PH ? EMPTY : payload('0'), {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    w.plan.detail = {nike: [missing(PH)]};
    for (let i = 0; i < 200; i++) { await c.details(); w.t += 5; }
    const at = callsOf(w, PH).map(x => x.t), gaps = at.slice(1).map((t, i) => t - at[i]);
    assert.ok(gaps.length >= 20, `málo pokusov na dôkaz okna: ${gaps.length}`);
    assert.deepEqual([...new Set(gaps)], [30], `okno musí byť pevné 30 s, nie eskalácia: ${gaps.slice(0, 6)}`);
    // Tlak na cadence okno nevidí (P2 review): zostáva true, ale počet žiadostí drží okno, nie regulátor.
    assert.equal(c.hasCadencePressure(), true, 'tlak musí ostať pravdivý pre regulátor');
    assert.equal(callsOf(w, PH).length, at.length, 'počet pokusov musí ostať ohraničený oknom');
  }

  // (c) Zmena riadka plánu (začiatok) ruší okno okamžite; blízky zápas s kľúčmi (cieľ 30 s -> minGap 15 s)
  // obchádza okno a jeho kurzy idú do brány nezmenené.
  {
    let data = EMPTY;
    const w = world(path => detailOf(path) === PH ? data : payload('0'), {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    w.plan.detail = {nike: [missing(PH)]};
    await c.details();
    assert.equal(cd(c).active, 1, 'prázdny detail musí držať okno');
    w.t += 5;
    w.plan.detail = {nike: [[PH, 0, 0, w.t + 3600, null, 0, 0, 0, 0]]};     // zoznam posunul začiatok
    await c.details();
    assert.equal(callsOf(w, PH).length, 2, 'zmena začiatku musí zrušiť okno okamžite');
    // Blízky zápas s kľúčmi: minGap 15 s, okno 30 s -> bez bypassu by čakal 30 s.
    data = payload(PH);
    w.t += 16;
    w.plan.detail = {nike: [[PH, w.t - 300, 1, w.t + 1200, 2, w.t, 0, 0, 2]]};
    await c.details();
    assert.equal(callsOf(w, PH).length, 3, 'kľúče v pláne musia obnoviť detail napriek oknu');
    assert.deepEqual(w.sent.at(-1).data, trimNike(payload(PH)), 'skutočné kurzy sa musia odoslať nezmenené');
    assert.equal(c.lastDetail.get(PH), w.t);
    assert.equal(cd(c).tracked, 0, 'skutočné kurzy musia okno vyčistiť');
  }

  // (d) C4 overenie a hot lane okno obchádzajú – potlačené nesmú byť skutočné kurzy.
  {
    let data = EMPTY;
    const w = world(path => detailOf(path) === PH ? data : payload('0'), {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    w.plan.detail = {nike: [missing(PH)]};
    await c.details();
    assert.equal(cd(c).active, 1);
    data = payload(PH);
    const v = await c.verifyFixture({fixture_id: PH, deadline_at: w.t + 30});
    assert.equal(v.ok, true, 'C4 overenie musí prejsť aj počas okna');
    assert.equal(callsOf(w, PH).length, 2);
    data = EMPTY;
    w.t += 6;
    await c.details();                                   // ďalší prázdny detail -> nové okno
    assert.equal(cd(c).active, 1);
    w.t += 6;
    data = payload(PH);
    w.plan.at = w.t; w.plan.hot = {nike: [PH]};
    await c.hotOnce();
    assert.equal(callsOf(w, PH).length, 4, 'hot lane musí poslať detail napriek oknu');
    assert.equal(cd(c).tracked, 0, 'hot lane so skutočnými kurzami musí okno vyčistiť');
  }

  // (e) Pamäť okna je ohraničená 512 ID; najstarší záznam sa vypratá, najnovší drží.
  {
    const w = world(path => /extended\/sport-event-id/.test(path) ? EMPTY : payload('0'),
      {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    const ids = Array.from({length: 600}, (_, i) => String(100000 + i));
    w.plan.detail = {nike: ids.map(id => missing(id))};
    for (let i = 0; i < 10; i++) { await c.details(); w.t += 1; }   // 600 pokusov za 10 s
    assert.equal(cd(c).tracked, 512, 'pamäť okna musí ostať na 512 ID');
    w.t += 6;
    w.plan.detail = {nike: [missing(ids[0])]};
    const before = callsOf(w, ids[0]).length;
    await c.details();
    assert.equal(callsOf(w, ids[0]).length, before + 1, 'vyprataný záznam musí dovoliť nový pokus');
    w.plan.detail = {nike: [missing(ids.at(-1))]};
    const beforeLast = callsOf(w, ids.at(-1)).length;
    await c.details();
    assert.equal(callsOf(w, ids.at(-1)).length, beforeLast, 'najnovší záznam ostáva v okne');
  }

  // (f) Recovery pri NEZMENENOM overview: po štyroch prázdnych odpovediach sa objavia kurzy a musia
  // odísť do brány najneskôr do 30 s (žiadne potlačenie skutočnej obnovy).
  {
    let data = EMPTY;
    const w = world(path => detailOf(path) === PH ? data : payload('0'), {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    w.plan.detail = {nike: [missing(PH)]};
    for (let i = 0; i < 600 && callsOf(w, PH).length < 4; i++) { await c.details(); w.t += 1; }
    assert.equal(callsOf(w, PH).length, 4, 'chyba: bez štyroch prázdnych odpovedí nemá test zmysel');
    const before = callsOf(w, PH).length, t0 = w.t;
    data = payload(PH);                                  // kurzy bez zmeny plánu
    let delay = null;
    for (let i = 0; i < 120 && delay === null; i++) {
      const at = w.t;
      await c.details();
      if (callsOf(w, PH).length > before) delay = at - t0;
      w.t += 1;
    }
    assert.ok(delay !== null && delay <= 30, `objavenie kurzov trvalo ${delay} s (max 30)`);
    const odds = w.sent.filter(x => x.data && x.data.sportEvents && x.data.sportEvents.length).at(-1);
    assert.deepEqual(odds?.data, trimNike(payload(PH)), 'odoslané kurzy nesú iný obsah než odpoveď');
    assert.equal(c.lastDetail.get(PH), odds.captured_at, 'čas potvrdenia nesedí s odoslanou odpoveďou');
    assert.equal(cd(c).tracked, 0, 'po skutočných kurzoch musí okno zmiznúť');
  }

  // (g) Hodiny: spätný skok okno zruší (fail-open), malý spätný skok ho nepredĺži, dopredný ho ukončí.
  {
    const w = world(path => detailOf(path) === PH ? EMPTY : payload('0'), {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    w.plan.detail = {nike: [missing(PH)]};
    for (let i = 0; i < 600 && callsOf(w, PH).length < 4; i++) { await c.details(); w.t += 1; }
    const t0 = w.t;
    w.t -= 3600;                                          // veľký spätný skok
    await c.details();
    assert.equal(cd(c).active, 0, 'spätný skok hodín nesmie okno predĺžiť');
    w.t = t0 - 10;                                        // malý spätný skok
    const before = callsOf(w, PH).length;
    let delay = null;
    for (let i = 0; i < 120 && delay === null; i++) {
      const at = w.t;
      await c.details();
      if (callsOf(w, PH).length > before) delay = at - (t0 - 10);
      w.t += 1;
    }
    assert.ok(delay !== null && delay <= 40, `čakanie po spätnom skoku ${delay} s (max 40)`);
    const beforeFwd = callsOf(w, PH).length;
    w.t += 3600;
    await c.details();
    assert.ok(callsOf(w, PH).length > beforeFwd, 'dopredný skok hodín musí okno ukončiť');
  }

  // (h) Legacy plán bez polí riadka má vlastnú obnovu REFRESH_SEC (60 s); okno doň nezasahuje.
  {
    const w = world(path => detailOf(path) === PH ? EMPTY : payload('0'), {cfg: {freshness_mode: 'unified_300s'}});
    const c = new NikeCollector({...w.d, generation: 7, networkPaced: true});
    w.plan.wanted = {nike: [PH]};
    for (let i = 0; i < 700; i++) { await c.details(); w.t += 1; }
    const at = callsOf(w, PH).map(x => x.t), gaps = at.slice(1).map((t, i) => t - at[i]);
    assert.ok(at.length >= 6, `legacy plán má len ${at.length} pokusov za 700 s`);
    assert.ok(Math.max(...gaps) <= 60, `legacy medzera ${Math.max(...gaps)} s (max 60)`);
    assert.equal(c.stat.emptyCooldownSkips, 0, 'legacy vetva nemá čo preskakovať (vlastná obnova 60 s)');
  }
}

console.log('nike: všetky testy prešli ✅ (vrátane Wave 1 v2 + R20 + #102)');
