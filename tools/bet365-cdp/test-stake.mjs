// Testy zberača Stake bez siete a bez Chrome: atrapa GraphQL odpovedá na telo požiadavky.
// Pokrývajú kontrakt so zdieľaným jadrom (C1/C4/C5/C7) aj Python bránou (surebet/bookmakers/stake/cdp_source.py):
// doložené dotazy bez vymyslených sond, stránkované objavovanie turnajov, stránkovaný prechod turnaja
// (vrátane neúplného prechodu bez práva na odstránenie), ohraničené plánovanie s férovou rezervou pozadia,
// boost ako prioritu (nie ďalšiu požiadavku), presný dôkaz jedného zápasu pri revalidácii, terminálne odmietnutie
// (403/429/challenge) bez opakovania a tvar uploadu, aký čaká Python (`data.native`, root `started_at`).
import assert from 'node:assert/strict';
import * as stakeMod from './stake.mjs';
import {StakeCollector, validRow, trimFixture, Q_ESPORTS, Q_DISCOVER, Q_FULL, Q_FULL_P, Q_DETAIL,
  PAGE, DISC_LIMIT, MAX_DISC_PAGES, STAKE_ORIGIN, PRE_MAX_AGE, UNIFIED_MAX_AGE} from './stake.mjs';
import {overlapSnapshot} from './overlap.mjs';

const fixture = (i, priced = false, opts = {}) => ({
  id: opts.id !== undefined ? opts.id : 1000000 + i,
  slug: opts.slug !== undefined ? opts.slug : 'a-b-' + i,
  name: opts.name ?? 'A - B', status: opts.status ?? 'active',
  data: {
    __typename: opts.typename ?? 'SportFixtureDataMatch', startTime: '2026-11-24T20:00:00Z',
    isOutright: opts.outright === true, teams: [{name: 'A', qualifier: 'home'}, {name: 'B', qualifier: 'away'}],
  },
  group: priced ? [{name: 'main', templates: [{extId: opts.tplExtId ?? '1', name: 'Víťaz', markets: [{extId: opts.mktExtId ?? '1', specifiers: opts.spec ?? '',
    status: opts.mktStatus ?? 'active', outcomes: [{extId: '1', odds: 2.1, active: opts.selInactive !== '1'},
      {extId: '2', odds: opts.sel2Odds ?? 3.6, active: true}, {extId: '3', odds: 3.4, active: true}]}]}]}] : [],
});
const trow = (cat, tour, fc = 2) => ({id: 'tid-' + cat + '-' + tour, slug: tour, name: tour,
  category: {slug: cat, name: cat}, fixtureCount: fc});
const discPage = list => ({data: {slugSport: {tournamentList: list}}});
const fxPage = rows => ({data: {slugTournament: {fixtureList: rows}}});
const tour = key => { const [sport, tail] = key.split('|'); const [category, tournament] = tail.split('/');
  return {sport, category, tournament, fixtureCount: 2, passAt: 0, passStarted: 0, pagesDone: 1, lastEnd: '', evalCache: null}; };

function world(handler, cfg = {}, plan = {at: 5000}) {
  const w = {t: 5000, sent: [], calls: [], plan, said: [], saved: 0, saves: []};
  w.d = {
    now: () => w.t,
    sleep: async ms => { w.t += ms / 1000; },
    upload: async item => { w.sent.push(item); },
    plan: () => w.plan,
    say: (...a) => w.said.push(a.join(' ')),
    cfg: {stake_sports: ['soccer'], ...cfg},
    load: () => ({}), save: p => { w.saved++; w.saves.push(p); },
    evalAsync: async expr => {
      const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
      w.calls.push({query: body.query, vars: body.variables, t: w.t});
      const r = handler(body.query, body.variables, w);
      if (r && r.__raw) return JSON.stringify(r.__raw);
      if (r === undefined || r === null) return JSON.stringify({s: 0, e: 'boom'});
      if (typeof r === 'number') return JSON.stringify({s: r});
      return JSON.stringify({s: 200, t: JSON.stringify(r)});
    },
  };
  return w;
}
const posts = w => w.sent.filter(x => x.url === STAKE_ORIGIN + '/_api/v1/graphql');
const isDisc = q => /slugSport/.test(q);
const isDetail = q => /slugFixture/.test(q);
const isPass = q => /slugTournament/.test(q);
// Turnaje vopred objavené: ďalšia discovery nie je splatná (inak by plánovanie vybralo discovery).
const seed = (c, w, keys) => { c.lastProbe = w.t; for (const k of keys) c.tours.set(k, tour(k)); };

// --- 1. Doložené tvary dotazov (Mirov zberač + archív scrapery-porovnavac); žiadne vymyslené sondy
assert.ok(Q_ESPORTS.includes('sportType: esport') && Q_ESPORTS.includes('limit: 60'), 'esport sonda doloženého tvaru');
assert.equal('Q_SPORTLIST' in stakeMod, false, 'žiadna širšia sonda sportList bez sportType (nedoložená)');
assert.ok(Q_DISCOVER.includes('tournamentList(type: active, limit: 300, offset: $offset)'), 'turnaje sa stránkujú doloženým tvarom');
assert.ok(Q_DISCOVER.includes('category{ slug name }') && !Q_DISCOVER.includes('categoryList'), 'kategória inline, žiadny categoryList');
assert.ok(!Q_FULL.includes('offset') && !Q_FULL.includes('$groups') && Q_FULL_P.includes('offset: $offset'),
  'prvá stránka overená bez offsetu, plný dotaz bez filtra skupín');
assert.ok(Q_FULL.includes('group: groups(status: [active, suspended, deactivated])'),
  'plný prechod číta všetky skupiny a stavy cez priamy alias `group`');
assert.ok(Q_DETAIL.includes('slugFixture(fixture:$f)'), 'cielený detail doloženého tvaru');
assert.equal(PAGE, 50); assert.equal(DISC_LIMIT, 300); assert.equal(MAX_DISC_PAGES, 5);

// --- 2. validRow: opaque/nečíselné id a outright sa NEZAHADZUJÚ, fail-closed je len na neznámy riadok
assert.equal(validRow(fixture(1)), true);
assert.equal(validRow({id: 'uuid-9f8e', slug: 'a-b', data: {__typename: 'SportFixtureDataOutright'}}), true,
  'outright s platným slugom je platný riadok (Python ho drží v raw, len nezaradí do párovania)');
assert.equal(validRow(fixture(1, false, {outright: true})), true, 'isOutright v Match fragmente je stále platný riadok');
assert.equal(validRow({id: '100', slug: 'a-b', data: null}), false, 'bez data nie je identita');
assert.equal(validRow({id: '100', slug: 'a-b', data: {}}), false, 'bez __typename nie je dôkaz typu');
assert.equal(validRow({id: '', slug: 'a-b', data: {__typename: 'X'}}), false, 'prázdne id');
assert.equal(validRow({id: 'a|b', slug: 'a-b', data: {__typename: 'X'}}), false, 'id nesmie niesť oddeľovač trace');
assert.equal(validRow({id: -5, slug: 'a-b', data: {__typename: 'X'}}), false, 'záporné id');
assert.equal(validRow({id: 0, slug: 'a-b', data: {__typename: 'X'}}), false, 'nulové id');
assert.equal(validRow({id: true, slug: 'a-b', data: {__typename: 'X'}}), false, 'bool id');
assert.equal(validRow({id: 1, slug: 'BAD SLUG', data: {__typename: 'X'}}), false, 'neplatný slug');
assert.equal(trimFixture({id: 'uuid-1', slug: 'a-b', group: [{name: 'main', templates: []}]}).id, 'uuid-1',
  'trimFixture prenáša nečíselné natívne id bez zmeny');

// --- 3. Objavovanie turnajov je stránkované offsetom; krátka stránka ukončí prechod bez medzery
{
  const page0 = Array.from({length: DISC_LIMIT}, (_, i) => trow('cat', 't' + i));
  const w = world((q, v) => (isDisc(q) ? discPage(v.offset === 0 ? page0 : [trow('cat', 'last')]) : null));
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  const pages = w.calls.filter(x => isDisc(x.query));
  assert.equal(pages.length, 2, 'plná stránka = ďalší offset');
  assert.deepEqual(pages.map(x => x.vars.offset), [0, DISC_LIMIT]);
  assert.equal(c.tours.size, DISC_LIMIT + 1, 'obe strany sa započítali');
  assert.equal(c.stat.disc_pages, 2);
  assert.equal(c.state().gaps.includes('discover_capped:soccer'), false, 'krátka stránka = úplné pokrytie športu');
  assert.equal(c.state().gaps.includes('discover_empty:soccer'), false);
}

// --- 4. Strop strán objavovania: stále plné strany = priznaná medzera, turnaje sa nemažu
{
  const full = Array.from({length: DISC_LIMIT}, (_, i) => trow('c', 't' + i));
  const w = world(() => discPage(full));
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  assert.equal(w.calls.length, MAX_DISC_PAGES, 'posun končí po piatich stranách (Miro)');
  assert.ok(c.state().gaps.includes('discover_capped:soccer'), 'odrezaný zoznam turnajov je viditeľná medzera');
}

// --- 5. SRL/simulované turnaje sa nečítajú vôbec a sú spočítané; null slugSport turnaje nemaže
{
  const w = world(() => discPage([trow('srl-liga', 'playoffs'), trow('cat', 'ok')]));
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  assert.equal(c.tours.size, 1, 'SRL turnaj sa nezaloží');
  assert.equal(c.stat.filtered_srl, 1);
  const w2 = world(() => discPage([trow('cat', 'ok')]));
  const c2 = new StakeCollector(w2.d);
  await c2.discover('soccer');
  assert.equal(c2.tours.size, 1);
  w2.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({data: {slugSport: null}})});
  await c2.discover('soccer');
  assert.equal(c2.tours.size, 1, 'null slugSport nie je dôkaz konca turnajov');
  assert.ok(c2.state().gaps.includes('discover_empty:soccer'));
}

// --- 6. Prechod turnaja: stránkovacie polia, root `started_at`, outright zostáva, neplatný riadok vypadne
{
  const w = world((q) => {
    if (isDisc(q)) return discPage([trow('cat', 't')]);
    if (isPass(q)) return fxPage([fixture(1, true), fixture(2, true, {outright: true}),
      {id: '', slug: 'x', data: {__typename: 'SportFixtureDataMatch'}}]);
    return null;
  }, {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const sent = posts(w);
  assert.equal(sent.length, 1, 'jedna požiadavka = jedna stránka = jeden upload');
  const item = sent[0];
  assert.equal(typeof item.started_at, 'number', 'root `started_at` (čas štartu požiadavky) pre Python');
  assert.equal('started_at' in item.data, false, 'žiadny vnorený čas (Python berie root `started_at`)');
  assert.equal(item.data.native, true);
  assert.deepEqual(Object.keys(item.data).sort(),
    ['fx', 'light', 'more', 'native', 'page', 'pass', 'path', 'rows', 'sport', 'tournament'].sort(),
    'presná sada kľúčov, akú číta cdp_source.accept');
  assert.equal(item.data.rows, 3, 'rows = surový počet riadkov fixtureList (Python z neho počíta úplnosť)');
  assert.equal(item.data.fx.length, 2, 'neplatný riadok (prázdne id) sa filtruje, outright ostáva');
  assert.equal(item.data.page, 0); assert.equal(item.data.more, false); assert.equal(item.data.pass % 1, 0);
  assert.equal(item.data.tournament.fixtureCount, 2, 'fixtureCount ide do meta (Python podľa neho pozná úplnosť)');
  assert.equal(item.data.tournament.category.name, 'cat', 'názov kategórie pre Fixture.competition');
  assert.equal(c.stat.outright, 1, 'outright je spočítaný, nie zahodený');
  assert.deepEqual([...c.fxIndex.keys()], ['1000001', '1000002']);
  assert.equal(c.fxIndex.get('1000001').key, 'soccer|cat/t');
}

// --- 7. Prvá stránka bez `offset` v dotaze, ďalšie so `offset`; neúplný prechod nemá právo odstrániť
{
  const w = world((q, v) => {
    if (isDisc(q)) return discPage([trow('cat', 't', 120)]);
    return fxPage(Array.from({length: PAGE}, (_, k) => fixture((v.offset || 0) + k, true)));
  }, {stake_pages: 3}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const full = posts(w);
  assert.equal(full.length, 3, 'strop `stake_pages`');
  assert.deepEqual(full.map(x => x.data.page), [0, 1, 2]);
  assert.ok(full.every(x => x.data.more === true && x.data.rows === PAGE), 'posledná plná stránka = more: true (nič sa nemaže)');
  assert.deepEqual(w.calls.filter(x => isPass(x.query)).map(x => x.vars.offset), [undefined, PAGE, 2 * PAGE]);
  assert.equal(w.calls.find(x => isPass(x.query)).query.includes('offset'), false, 'prvá stránka bez argumentu offset');
  assert.ok(c.state().gaps.includes('pass_capped:soccer|cat/t'), 'nedokončený prechod = priznaná diera');
  assert.equal(c.stat.passes_capped, 1);
}

// --- 8. Chýbajúci `fixtureList` (null / mimo poľa) NIE je prázdny turnaj: neposiela sa (fail closed)
{
  let resp = () => ({data: {slugTournament: {fixtureList: null}}});
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : resp()));
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  assert.equal(posts(w).length, 0, 'chýbajúci fixtureList by s rows: 0 zmazal kurzy turnaja');
  assert.equal(c.stat.invalid, 1);
  resp = () => fxPage([]);                            // prázdny (ale platný) zoznam sa posiela – turnaj nemá zápasy
  await c.pass('soccer|cat/t');
  assert.equal(posts(w).length, 1);
  assert.equal(posts(w)[0].data.rows, 0);
  assert.deepEqual(posts(w)[0].data.fx, []);
}

// --- 9. Panel bez plánu brány: jedna požiadavka, bez stránkovacích polí (dnešný tvar pre starý panel)
{
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : fxPage([fixture(1, true)])));
  const c = new StakeCollector(w.d);
  assert.equal(c.gateway, false);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const p = posts(w);
  assert.equal(p.length, 1);
  assert.equal('page' in p[0].data, false);
  assert.equal('pass' in p[0].data, false);
  assert.equal(p[0].data.light, false);
}

// --- 10. Terminálne odmietnutie: 403 zastaví zber, uloží stav, nahlási bráne a už nič neopakuje
{
  const w = world(() => 403);
  const c = new StakeCollector(w.d);
  assert.equal(await c.gql(Q_ESPORTS, {}, 'discovery'), null);
  assert.ok(c.blocked(), 'po 403 je zber zastavený');
  assert.ok(c.blockedUntil > w.t, 'blockedUntil v budúcnosti');
  assert.equal(w.saves.some(p => p && Number(p.blockedUntil) > w.t), true, 'blockedUntil sa uloží (prežije reštart)');
  assert.ok(w.sent.some(x => x.url === STAKE_ORIGIN + '/__surebet_blocked' && x.data.status === 403), 'hlásenie bráne');
  assert.ok(w.said.some(s => /zastaven/i.test(s)), 'viditeľná hláška');
  assert.equal(await c.gql(Q_ESPORTS, {}, 'discovery'), null, 'žiadne opakovanie');
  assert.equal(w.calls.length, 1, 'po zákaze ani jedna ďalšia požiadavka');
}
{
  const w = world(() => ({__raw: {s: 429, retry: '60'}}));
  const c = new StakeCollector(w.d);
  await c.gql(Q_ESPORTS, {}, 'discovery');
  assert.ok(c.blocked(), '429 + Retry-After zastaví zber');
  assert.ok(c.blockedUntil - w.t >= 60, 'Retry-After sa rešpektuje');
}
{
  const w = world(() => ({__raw: {s: 'challenge'}}));
  const c = new StakeCollector(w.d);
  await c.gql(Q_ESPORTS, {}, 'discovery');
  assert.ok(c.blocked(), 'overovacia stránka = terminálne zastavenie');
  assert.equal(w.sent[0].data.status, 'challenge');
}
for (const [extensions, status] of [[{code: 'FORBIDDEN'}, 403], [{code: 'UNAUTHENTICATED'}, 401],
                                    [{http: {status: 429}}, 429]]) {
  const w = world(() => ({data: {slugSport: null}, errors: [{extensions}]}));
  const c = new StakeCollector(w.d);
  assert.equal(await c.gql(Q_ESPORTS, {}, 'discovery'), null);
  assert.equal(w.sent[0].data.status, status);
  await c.gql(Q_ESPORTS, {}, 'discovery');
  assert.equal(w.calls.length, 1, 'odmietnutie v GraphQL nesmie pokračovať ani pri HTTP 200');
}

// --- 11. Ostatné chyby: HTML namiesto JSON = challenge, GraphQL errors = nepoužitá odpoveď, preveľká/host
{
  const w = world(() => ({__raw: {s: 200, t: '<!doctype html><html><body>challenge</body></html>'}}));
  const c = new StakeCollector(w.d);
  assert.equal(await c.gql(Q_ESPORTS, {}, 'discovery'), null);
  assert.ok(c.blocked(), 'HTML 200 = overovacia/přihlašovacia stránka, nie prázdny zoznam');
}
{
  const w = world(() => ({__raw: {s: 200, t: JSON.stringify({errors: [{message: 'nope'}], data: {}})}}));
  const c = new StakeCollector(w.d);
  const out = await c.gql(Q_ESPORTS, {}, 'discovery');
  assert.equal(out.errors.length, 1, 'errors sa vrátia ako signál, nie ticho prázdny zoznam');
  assert.equal(c.stat.gql_errors, 1);
  assert.equal(c.stat.ok, 0);
}
{
  const w = world(() => -3);
  const c = new StakeCollector(w.d);
  assert.equal(await c.gql(Q_ESPORTS, {}, 'discovery'), null);
  assert.equal(c.stat.oversize, 1); assert.equal(c.stat.fail, 1);
}
{
  const w = world(() => ({__raw: {s: -2, h: 'example.com'}}));
  const c = new StakeCollector(w.d);
  assert.equal(await c.gql(Q_ESPORTS, {}, 'discovery'), null);
  assert.equal(c.wrongHost, 1, 'iný hostiteľ = žiadna požiadavka voči Stake');
}

// --- 12. Ohraničené plánovanie: pri plnej fronte sa nepridáva ďalšia práca (fast + background)
{
  const w = world(() => discPage(Array.from({length: 8}, (_, i) => trow('cat', 't' + i))), {stake_disc_sec: 1e9});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  c.lastProbe = w.t;
  c.poolSize = 3; c.pagesAhead = 2;
  let queued = 5, submitted = 0;
  c.ensurePool = () => ({status: () => ({queued, active_workers: 0, worker_limit: 3, deduplicated: 0, by_layer: {}}),
    submit: () => { submitted++; queued++; return {promise: Promise.resolve(), deduplicated: false}; }, stop() {}});
  await c.schedule();
  assert.equal(submitted, 0, 'fronta 5 >= poolSize 3 + pagesAhead 2 = žiadna ďalšia práca');
  queued = 2;
  await c.schedule();
  assert.equal(submitted, 3, 'fronta sa doplní presne po strop poolSize + pagesAhead');
}

// --- 13. Férová rezerva pozadia: podiel background výberov pod rezervou vynúti najstaršie pozadie
{
  const w = world(() => null, {stake_disc_sec: 1e9});
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false,
    fixtures: {'1000001': {bookmaker_count: 2, identity_provenance: 'verified_registry'}}}}};
  seed(c, w, ['soccer|cat/scored', 'soccer|cat/plain']);
  for (const k of ['soccer|cat/scored', 'soccer|cat/plain']) { c.tours.get(k).passAt = 4000; c.tourFx.set(k, new Set()); }
  c.tourFx.set('soccer|cat/scored', new Set(['1000001']));
  c.tourFx.set('soccer|cat/plain', new Set(['1000002']));
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/scored', start: 1795542300, at: 1000});
  c.fxIndex.set('1000002', {slug: 'a-b-2', key: 'soccer|cat/plain', start: 1795542300, at: 1000});
  c.bgWindow = new Array(64).fill(0);                // doteraz takmer len scored: rezerva žiada pozadie
  const job = c.pickJob(w.t);
  assert.equal(job.kind, 'pass');
  assert.equal(job.key, 'soccer|cat/plain', 'rezerva dá najstaršie nespárované pozadie');
  assert.equal(job.lane, 'background');
  c.bgWindow = new Array(64).fill(1);                // podiel pozadia je splnený: vyhráva score (overlap)
  assert.equal(c.pickJob(w.t).key, 'soccer|cat/scored');
}

// --- 14. Boost je priorita zo zdieľaného signálu a platí aj pri stale overlap (inak by vypadol)
{
  const w = world(() => null, {stake_disc_sec: 1e9});
  const c = new StakeCollector(w.d);
  seed(c, w, ['soccer|cat/t']);
  c.tourFx.set('soccer|cat/t', new Set(['1000001']));
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: null, at: 1000});
  const stale = overlapSnapshot({at: 5000, boost: {stake: ['1000001']}}, 'stake');
  assert.equal(stale.stale, true, 'bez plan.overlap je signál stale');
  const ev = c.evalTour('soccer|cat/t', w.t, stale);
  assert.equal(ev.background, false, 'boost znamená spárovaný (nie pozadie) aj pri stale signále');
  assert.ok(ev.weight >= 8 && ev.goal < 240, 'boost = vyššia váha a kratší cieľ: ' + JSON.stringify([ev.weight, ev.goal]));
  assert.equal(overlapSnapshot({at: 5000}, 'stake').boostSet.size, 0, 'bez boostu žiadne zvýhodnenie');
  assert.equal(c.state().boosted, 0);
  w.plan = {at: 5000, disabled: [], boost: {stake: ['1000001']}};
  assert.equal(c.state().boosted, 1, 'boost je viditeľný v stave');
}

// --- 15. Revalidácia: fresh_enough bez požiadavky, force_fresh ju obíde, presný dôkaz slug+id
{
  const w = world((q) => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null));
  const c = new StakeCollector(w.d);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: w.t});
  const fresh = await c.verifyFixture({fixture_id: '1000001', max_confirmed_age_sec: 15});
  assert.deepEqual([fresh.ok, fresh.status], [true, 'fresh_enough']);
  assert.equal(w.calls.length, 0, 'čerstvé potvrdenie = žiadna požiadavka voči Stake');
  const forced = await c.verifyFixture({fixture_id: '1000001', force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([forced.ok, forced.status, forced.deduplicated], [true, 'refreshed', false]);
  const detailPost = posts(w).pop();
  assert.equal(detailPost.data.detail, true, 'detail je striktne aditívny (Python podľa `detail` nikdy nemaže)');
  assert.equal(typeof detailPost.started_at, 'number');
  assert.equal(detailPost.data.rows, 1);
  assert.equal(detailPost.data.path, 'cat/t', 'platná cesta pre Python (`^[a-z0-9-]+/[a-z0-9-]+$`)');
  assert.equal(detailPost.data.tournament.fixtureCount, null, 'turnaj nie je v katalógu: meta je prázdna, nie vymyslená');
}

// --- 16. Revalidácia: cudzí zápas (iný slug alebo iné id) nie je dôkaz, neznámy zápas = not_found
{
  let resp = {data: {slugFixture: fixture(9, true, {id: 999, slug: 'other-match'})}};
  const w = world((q) => (isDetail(q) ? resp : null));
  const c = new StakeCollector(w.d);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: 0});
  const bad = await c.verifyFixture({fixture_id: '1000001', deadline_at: w.t + 30});
  assert.equal(bad.ok, false, 'odpoveď iného zápasu nesmie potvrdiť kandidáta');
  resp = {data: {slugFixture: fixture(1, true, {id: 1000002, slug: 'a-b-1'})}};   // správny slug, cudzie id
  const bad2 = await c.verifyFixture({fixture_id: '1000001', deadline_at: w.t + 30});
  assert.equal(bad2.ok, false, 'rovnaký text mena nestačí, rozhoduje natívne id');
  const missing = await c.verifyFixture({fixture_id: 'nope'});
  assert.deepEqual([missing.ok, missing.status], [false, 'not_found']);
  assert.equal((await c.verifyFixture({fixture_id: ''})).status, 'invalid_request');
}

// --- 17. Revalidácia: deadline a zastavený zdroj sa neobchádzajú
{
  const w = world((q) => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null));
  const c = new StakeCollector(w.d);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1, at: 0});
  const late = await c.verifyFixture({fixture_id: '1000001', deadline_at: w.t - 1});
  assert.deepEqual([late.ok, late.status], [false, 'timeout']);
  assert.equal(w.calls.length, 0, 'po termíne sa neposiela');
  w.plan = {at: 5000, disabled: ['stake']};
  const off = await c.verifyFixture({fixture_id: '1000001', deadline_at: w.t + 30});
  assert.deepEqual([off.ok, off.status], [false, 'source_unavailable']);
  assert.equal(w.calls.length, 0, 'zakázaný zdroj: žiadna požiadavka');
}

// --- 18. Súbežná revalidácia toho istého zápasu = jedna požiadavka (in-flight dedup)
{
  const w = world((q) => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null));
  const c = new StakeCollector(w.d);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1, at: 0});
  const a = c.verifyFixture({fixture_id: '1000001', deadline_at: w.t + 30});
  const b = c.verifyFixture({fixture_id: '1000001', deadline_at: w.t + 30});   // hneď, prvý fetch je ešte v behu
  const [ra, rb] = await Promise.all([a, b]);
  assert.equal(ra.ok && rb.ok, true);
  assert.equal(w.calls.filter(x => isDetail(x.query)).length, 1, 'dve súbežné požiadavky = jedna voči Stake');
  assert.equal(rb.deduplicated, true, 'druhá čakala na výsledok prvej');
}

// --- 19. Rozpočet: aj bez čitateľnej zdieľanej konfigurácie je tempo fail-closed na 1/s
{
  const w = world(() => discPage([]), {stake_rps: 10});
  const c = new StakeCollector(w.d);
  assert.equal(c.rate, 1, 'operátorský cieľ 10/s nesmie prekročiť autorizovaný strop 1/s');
  assert.equal(c.adaptive.snapshot().hard_max_rps, 1);
  const broken = world(() => discPage([]), {stake_rps: 10, bookmakers_config: '/nonexistent/bookmakers.json'});
  const c2 = new StakeCollector(broken.d);
  assert.equal(c2.rate, 1, 'nečitateľná zdieľaná konfigurácia = fail-closed 1/s');
  assert.ok(/fail-closed/.test(c2.configError), 'chýbajúca konfigurácia je viditeľná: ' + c2.configError);
  assert.equal(c2.state().config_error, c2.configError);
}

// --- 20. Interoperabilita stavu: polia, ktoré číta panel/Inspector, majú stabilný tvar
{
  const w = world(() => discPage([trow('cat', 't')]));
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  const st = c.state();
  for (const k of ['site', 'rps', 'blocked_for', 'requests', 'discoveries', 'disc_pages', 'passes', 'passes_capped',
    'pages', 'fixtures', 'outright', 'filtered_srl', 'sports', 'tours', 'gaps', 'lanes', 'probe', 'worker_pool',
    'config_error', 'candidate_ttl_sec']) assert.ok(k in st, 'stav musí mať ' + k);
  assert.equal(st.site, 'stake');
  assert.equal(st.tours, 1);
  assert.equal(Number.isFinite(st.rps), true);
  assert.equal(c.candidateTtlSec, PRE_MAX_AGE, 'legacy politika = 120 s');
  const w2 = world(() => discPage([]), {freshness_mode: 'unified_300s'});
  assert.equal(new StakeCollector(w2.d).candidateTtlSec, UNIFIED_MAX_AGE, 'unified politika = 300 s');
}

// --- 21. Presný dôkaz trhu/výberu: `ok` znamená presne požadovaný trh a výber, nie hocijaký zápas
{
  const w = world((q) => {
    if (isDisc(q)) return discPage([trow('cat', 't')]);
    if (isDetail(q)) return {data: {slugFixture: fixture(1, true)}};
    return fxPage([fixture(1, true)]);
  }, {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const calls = w.calls.length;
  // presný trh aj výber z vlastného pozorovania: bez anomálie = fresh_enough bez požiadavky
  const exact = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.deepEqual([exact.ok, exact.status], [true, 'fresh_enough']);
  assert.equal(w.calls.length, calls, 'presne potvrdený trh = žiadna požiadavka voči Stake');
  assert.equal(c.stat.verifyOk, 1);
  // iný trh s TOU ISTOU cenou (súrodenec) nie je dôkaz presne požadovaného trhu – aj po čerstvom detaile
  const sibling = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt999'], selection_ids: ['1'], force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([sibling.ok, sibling.status], [false, 'not_found'], 'rovnaká cena v inom trhu nepotvrdzuje');
  assert.ok(w.calls.slice(calls).some(x => isDetail(x.query)), 'overenie si vyžiadalo cielený detail, ale neuspelo');
  // trh iného zápasu nie je dôkaz a ani sa neposiela požiadavka
  const beforeForeign = w.calls.length;
  const foreign = await c.verifyFixture({fixture_id: '1000001', market_ids: ['9999999:mkt1'], selection_ids: ['1'], force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([foreign.ok, foreign.status], [false, 'not_found']);
  assert.equal(w.calls.length, beforeForeign, 'cudzí trh sa ani neoveruje');
  // neznámy výber v požadovanom trhu nie je dôkaz
  const noSel = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['42'], force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([noSel.ok, noSel.status], [false, 'not_found']);
  assert.equal(c.stat.verifyFail, 3, 'lokálne počítadlá hovoria o presne požadovanom trhu/výbere');
}
// Pozastavený trh, neaktívny výber a neplatná cena výberu nie sú úspešná revalidácia.
{
  const cases = [
    [fixture(1, true, {mktStatus: 'suspended'}), ['mkt1'], ['1'], 'pozastavený trh'],
    [fixture(1, true, {selInactive: '1'}), ['mkt1'], ['1'], 'neaktívny výber'],
    [fixture(1, true, {sel2Odds: 'x'}), ['mkt1'], ['2'], 'neplatná cena výberu'],
  ];
  for (const [row, wantM, wantS, label] of cases) {
    const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : fxPage([row])), {}, {at: 5000, disabled: []});
    const c = new StakeCollector(w.d);
    await c.discover('soccer');
    await c.pass('soccer|cat/t');
    const r = await c.verifyFixture({fixture_id: '1000001', market_ids: wantM.map(k => '1000001:' + k), selection_ids: wantS, max_confirmed_age_sec: 15});
    assert.equal(r.ok, false, label + ' nie je ok');
  }
  // po force_fresh nesmie `ok` vzniknúť ani z čerstvého detailu so pozastaveným trhom
  const suspended = fixture(1, true, {mktStatus: 'suspended'});
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : q.includes('slugFixture') ? {data: {slugFixture: suspended}} : fxPage([suspended])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([r.ok, r.status], [false, 'not_found']);
  assert.ok(w.calls.some(x => isDetail(x.query)), 'detail sa vykonal, ale stav trhu ho nepotvrdil');
}
// Kľúč trhu bez natívneho extId musí sedieť s Python `market_key` (šablóna + špecifikátory).
{
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : fxPage([fixture(1, true, {mktExtId: '', tplExtId: '7', spec: 'total=2.5'})])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const mk = c.fxIndex.get('1000001').mk;
  assert.deepEqual([...mk.keys()], ['tpl7:total=2.5'], 'bez extId trhu je kľúč šablóna+špecifikátory');
}

// --- 22. Fast layer: preukázateľne prekrytá udalosť dostane vlastný cielený detail (nie len prechod turnaja)
{
  const w = world((q) => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null), {stake_disc_sec: 1e9});
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {active_arb: true}}}}};
  c.lastProbe = w.t;                                        // žiadna discovery nie je splatná
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: null, at: 4000});
  const job = c.pickJob(w.t);
  assert.deepEqual([job.kind, job.id, job.lane], ['detail', '1000001', 'fast'], 'prekrytý zápas = vlastný detail');
  await c.schedule();
  for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r));
  assert.ok(w.calls.some(x => isDetail(x.query)), 'detail sa naozaj vykonal (event-specific slugFixture)');
  assert.equal(posts(w).filter(x => x.data.detail === true).length, 1);
  assert.equal(c.stat.fast, 1);
  assert.ok(w.t - c.fxIndex.get('1000001').at <= 2, 'po detaile je vlastné pozorovanie čerstvé');
  assert.equal(c.pickJob(w.t), null, 'žiadne ďalšie opakovanie toho istého detailu (žiadna slučka)');
  // neprekrytý zápas vlastný detail nedostane (nový sken po sekunde)
  w.t += 2;
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {bookmaker_count: 1}}}}};
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: null, at: 0});
  assert.equal(c.pickJob(w.t), null, 'zápas bez preukázaného prekrytia vlastný detail nedostane');
}

// --- 23. Iný hostiteľ sa nepočíta ako požiadavka voči Stake (tempo ani pozadie)
{
  const w = world(() => ({__raw: {s: -2, h: 'example.com'}}));
  const c = new StakeCollector(w.d);
  await c.gql(Q_ESPORTS, {}, 'discovery');
  assert.equal(c.stat.requests, 0, 'stránka fetch nespustila – žiadna požiadavka voči Stake');
  assert.equal(c.stat.timeout, 0);
  assert.equal(c.wrongHost, 1);
}

// --- 24. Pozadie stránky nad rozpočtom: zberač prestane žiadať a stav to prizná
{
  const w = world(() => discPage([]));
  const c = new StakeCollector(w.d);
  assert.equal(c.backgroundOverBudget(), false);
  c.observeBackground(c.rate);
  assert.equal(c.backgroundOverBudget(), true, 'pozadie samo vyčerpalo rozpočet');
  assert.equal(c.adaptive.effective(), 0);
  const st = c.state();
  assert.equal(st.background_over_budget, true);
  assert.equal(st.background_rps, c.rate);
}

// --- 25. Telemetria kola: skutočné časy štartu a konca (nie round_start == round_end ani 0)
{
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : fxPage([fixture(1, true)])), {stake_disc_sec: 1e9}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  c.lastProbe = w.t; c.tours.set('soccer|cat/t', tour('soccer|cat/t'));
  await c.run(() => w.t > 5000 + 1.3);
  const st = c.state();
  assert.ok(st.rounds >= 2, 'aspoň dve kolá: ' + st.rounds);
  assert.ok(st.round_start >= 0 && st.round_end >= 0, 'časy kola sú zmerané, nie -1');
  assert.ok(st.round_sec !== null && st.round_sec > 0, 'trvanie kola je zmerané (obeh slučky): ' + st.round_sec);
  assert.ok(st.round_start > st.round_end, 'štart kola nie je totožný s koncom: ' + JSON.stringify([st.round_start, st.round_end]));
  assert.equal(st.running, false, 'kolo je ukončené');
  assert.equal(st.tick, st.rounds, 'tick nie je falošná nula');
}

// --- 26. force_fresh s čerstvou cache, ale odpoveď trh NEVRÁTI: staré potvrdenie nesmie prejsť
{
  const w = world((q) => {
    if (isDisc(q)) return discPage([trow('cat', 't')]);
    if (isDetail(q)) return {data: {slugFixture: fixture(1, true, {mktExtId: '2'})}};   // odpoveď bez mkt1
    return fxPage([fixture(1, true)]);
  }, {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const prior = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.equal(prior.status, 'fresh_enough', 'cache z prechodu je čerstvá');
  const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([r.ok, r.status], [false, 'not_found'], 'trh chýbajúci v čerstvej odpovedi nesmie prejsť zo staršej cache');
  assert.ok(w.calls.some(x => isDetail(x.query)), 'vykonal sa cielený detail');
}

// --- 27. Dva rôzne trhy so spoločným natívnym ID výberu (zjednotenie ako v bráne `_verify_proof`)
{
  const two = fixture(1, true);
  two.group = [
    {name: 'main', templates: [{extId: '1', markets: [{extId: '1', specifiers: '', status: 'active',
      outcomes: [{extId: '1', odds: 2.1, active: true}]}]}]},
    {name: 'main', templates: [{extId: '2', markets: [{extId: '2', specifiers: '', status: 'active',
      outcomes: [{extId: '1', odds: 3.0, active: true}]}]}]},
    {name: 'main', templates: [{extId: '3', markets: [{extId: '3', specifiers: '', status: 'active',
      outcomes: [{extId: '9', odds: 4.0, active: true}]}]}]},
  ];
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : q.includes('slugFixture') ? {data: {slugFixture: two}} : fxPage([two])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  assert.deepEqual([...c.fxIndex.get('1000001').mk.keys()], ['mkt1', 'mkt2', 'mkt3']);
  // Dva trhy + výbery = nejednoznačné zoskupenie: radšej odmietnuť, než hádať, ktorý trh nesie výber
  const both = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1', '1000001:mkt2'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.deepEqual([both.ok, both.status], [false, 'not_found'], 'nejednoznačné zoskupenie sa odmieta, nie háda');
  const only2 = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt2'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.equal(only2.ok, true, 'druhý trh má vlastný výber 1');
  const twoMarketsNoSel = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1', '1000001:mkt2'], selection_ids: [], max_confirmed_age_sec: 15});
  assert.equal(twoMarketsNoSel.ok, true, 'dva trhy bez výberov nie sú nejednoznačné (stačí ich stav)');
  const wrongMarket = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt3'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.equal(wrongMarket.ok, false, 'výber z iného trhu nie je dôkaz o požadovanom trhu');
}

// --- 28. Zakázaná stránka: žiadna požiadavka voči Stake, žiadny verify poll, žiadne kolo
{
  let polls = 0;
  const w = world(() => discPage([trow('cat', 't')]), {}, {at: 5000, disabled: ['stake']});
  w.d.api = async () => { polls++; return {ok: false, text: async () => '{}'}; };
  const c = new StakeCollector(w.d);
  assert.ok(c.verifyPoller, 'poller je pripravený');
  await c.run(() => w.t > 5000 + 3);
  assert.equal(w.calls.length, 0, 'zakázaná stránka: ani jedna požiadavka voči Stake');
  assert.equal(polls, 0, 'zakázaná stránka: žiadny verify poll');
  assert.equal(c.stat.requests, 0);
  assert.equal(c.state().rounds, 0, 'zakázaná stránka nezačína kolo (žiaden časovač zberu)');
}

// --- 29. Zlúčenie so súbežnou úlohou rešpektuje termín aj zákaz (nie `ok` z cudzieho výsledku)
{
  const w = {sent: [], calls: [], plan: {at: 0}, said: [], saved: 0};
  const d = {now: () => Date.now() / 1000, sleep: async () => {}, upload: async i => w.sent.push(i), plan: () => w.plan,
    say: () => {}, cfg: {stake_sports: ['soccer']}, load: () => ({}), save: () => {},
    evalAsync: async () => { w.calls.push(1); return JSON.stringify({s: 0}); }};
  const c = new StakeCollector(d);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1, at: 0});
  c.busy.add('detail:1000001');                       // súbežná úloha, ktorá sa nikdy nedokončí
  const r = await c.verifyFixture({fixture_id: '1000001', deadline_at: d.now() + 0.25});
  c.busy.delete('detail:1000001');
  assert.deepEqual([r.ok, r.status], [false, 'timeout'], 'termín platí aj pri čakaní na súbežnú úlohu');
  assert.equal(w.calls.length, 0, 'žiadna vlastná požiadavka');
  c.busy.add('detail:1000001');
  w.plan = {at: 0, disabled: ['stake']};
  const off = await c.verifyFixture({fixture_id: '1000001', deadline_at: d.now() + 30});
  c.busy.delete('detail:1000001');
  assert.equal(off.status, 'source_unavailable', 'zákaz počas čakania zruší pokus');
}

// --- 30. Rozporná tá istá natívna inštancia trhu v jednej odpovedi nie je dôkaz
{
  const dup = fixture(1, true);
  dup.group = [
    {name: 'main', templates: [{extId: '1', markets: [{extId: '1', specifiers: '', status: 'active',
      outcomes: [{extId: '1', odds: 2.1, active: true}]}]}]},
    {name: 'other', templates: [{extId: '1', markets: [{extId: '1', specifiers: '', status: 'active',
      outcomes: [{extId: '1', odds: 2.6, active: true}]}]}]},
  ];
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : q.includes('slugFixture') ? {data: {slugFixture: dup}} : fxPage([dup])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  assert.equal(c.fxIndex.get('1000001').mk.get('mkt1').conflict, true, 'rozpor v tvare inštancie je označený');
  const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.deepEqual([r.ok, r.status], [false, 'not_found'], 'rozporná inštancia nie je dôkaz');
}

// --- 31. `fixtureCount` null nie je nula: chýbajúci počet nesmie vyzerať ako úplný prechod
{
  const w = world((q) => (isDisc(q)
    ? discPage([{id: 'tid', slug: 't', name: 't', category: {slug: 'cat', name: 'cat'}}])   // bez fixtureCount
    : fxPage([fixture(1, true)])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  assert.equal(c.tours.get('soccer|cat/t').fixtureCount, null, 'chýbajúci počet zostáva null, nie 0');
  await c.pass('soccer|cat/t');
  const item = posts(w).pop();
  assert.equal(item.data.tournament.fixtureCount, null, 'null sa posiela ako null (Python z neho nesmie odvodiť odstránenie)');
  assert.equal(item.data.rows, 1, 'rows = surový počet riadkov fixtureList');
  // nula je autoritatívna len keď ju server naozaj pošle; záporné/nečíselné = chýbajúce
  for (const [raw, want] of [[7, 7], [0, 0], [-1, null], [null, null], ['x', null], [1.5, null]]) {
    const wx = world((q) => (isDisc(q) ? discPage([trow('cat', 't', raw)]) : fxPage([])), {}, {at: 5000, disabled: []});
    const cx = new StakeCollector(wx.d);
    await cx.discover('soccer');
    assert.equal(cx.tours.get('soccer|cat/t').fixtureCount, want, 'fixtureCount ' + JSON.stringify(raw) + ' -> ' + want);
  }
}

// --- 32. Detail musí byť PREMATCH open: live/suspended zápas nepotvrdzuje nič (ako Python `fixture_status`)
{
  for (const status of ['live', 'suspended', 'closed']) {
    const row = fixture(1, true, {status});
    const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : q.includes('slugFixture') ? {data: {slugFixture: row}} : fxPage([row])), {}, {at: 5000, disabled: []});
    const c = new StakeCollector(w.d);
    await c.discover('soccer');
    await c.pass('soccer|cat/t');
    const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], force_fresh: true, deadline_at: w.t + 30});
    assert.equal(r.ok, false, 'stav zápasu ' + status + ' nesmie potvrdiť trh');
    assert.equal(w.calls.some(x => isDetail(x.query)), true);
  }
}

// --- 33. Výber bez natívneho ID nie je identita (meno sa ako presný dôkaz nepoužíva)
{
  const anonymous = fixture(1, true);
  anonymous.group = [{name: 'main', templates: [{extId: '1', markets: [{extId: '1', specifiers: '', status: 'active',
    outcomes: [{name: 'Home', odds: 2.1, active: true}]}]}]}];
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : q.includes('slugFixture') ? {data: {slugFixture: anonymous}} : fxPage([anonymous])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  assert.equal(c.fxIndex.get('1000001').mk.get('mkt1').sels.size, 0, 'výber bez natívneho ID sa nezaznamená');
  const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['Home'], force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([r.ok, r.status], [false, 'not_found'], 'meno výberu nie je identita pre dôkaz');
}

// --- 34. Tá istá inštancia v jednej odpovedi raz active, raz suspended = rozpor (nie active)
{
  const mixed = fixture(1, true);
  mixed.group = [
    {name: 'main', templates: [{extId: '1', markets: [{extId: '1', specifiers: '', status: 'active',
      outcomes: [{extId: '1', odds: 2.1, active: true}]}]}]},
    {name: 'other', templates: [{extId: '1', markets: [{extId: '1', specifiers: '', status: 'suspended',
      outcomes: [{extId: '1', odds: 2.1, active: true}]}]}]},
  ];
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : q.includes('slugFixture') ? {data: {slugFixture: mixed}} : fxPage([mixed])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  assert.equal(c.fxIndex.get('1000001').mk.get('mkt1').conflict, true, 'active vs suspended pri rovnakej inštancii je rozpor');
  const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.deepEqual([r.ok, r.status], [false, 'not_found']);
}

// --- 35. Úspech po termíne nie je úspech: kontrola deadline je pred dôkazom
{
  const w = world((q) => {
    if (isDisc(q)) return discPage([trow('cat', 't')]);
    if (isDetail(q)) { w.t += 5; return {data: {slugFixture: fixture(1, true)}}; }   // odpoveď príde po termíne
    return fxPage([fixture(1, true)]);
  }, {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], force_fresh: true, deadline_at: w.t + 0.5});
  assert.deepEqual([r.ok, r.status], [false, 'timeout'], 'trh sa vrátil, ale po termíne = timeout');
  assert.ok(w.calls.some(x => isDetail(x.query)), 'detail sa stihol vykonať');
}

console.log('stake: všetky testy prešli ✅');
