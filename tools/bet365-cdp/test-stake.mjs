// Testy zberača Stake bez siete a bez Chrome: atrapa GraphQL odpovedá na telo požiadavky.
// Pokrývajú kontrakt so zdieľaným jadrom (C1/C4/C5/C7) aj Python bránou (surebet/bookmakers/stake/cdp_source.py):
// doložené dotazy bez vymyslených sond, stránkované objavovanie turnajov, stránkovaný prechod turnaja
// (vrátane neúplného prechodu bez práva na odstránenie), ohraničené plánovanie s férovou rezervou pozadia,
// boost ako prioritu (nie ďalšiu požiadavku), presný dôkaz jedného zápasu pri revalidácii, terminálne odmietnutie
// (403/429/challenge) bez opakovania a tvar uploadu, aký čaká Python (`data.native`, root `started_at`).
import assert from 'node:assert/strict';
import * as stakeMod from './stake.mjs';
import {StakeCollector, validRow, trimFixture, mkeyOf, Q_ESPORTS, Q_DISCOVER, Q_FULL, Q_FULL_P, Q_DETAIL,
  PAGE, DISC_LIMIT, MAX_DISC_PAGES, STAKE_ORIGIN, PRE_MAX_AGE, UNIFIED_MAX_AGE} from './stake.mjs';
import {overlapSnapshot} from './overlap.mjs';
import {createQueue} from './queue.mjs';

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
const posts = w => {
  const uploads = w.sent.filter(x => x.url === STAKE_ORIGIN + '/_api/v1/graphql');
  for (const {data} of uploads) {
    if (data.light || data.detail) assert.ok(!Object.hasOwn(data, 'stake_list_version'));
  }
  return uploads;
};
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
    ['fx', 'light', 'more', 'native', 'page', 'pass', 'path', 'rows', 'sport', 'stake_list_version', 'tournament'].sort(),
    'presná sada kľúčov, akú číta cdp_source.accept');
  assert.equal(item.data.light, false);
  assert.equal(item.data.stake_list_version, 1);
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
  assert.ok(full.every(({data}) => data.light === false && !data.detail && data.stake_list_version === 1),
    'aj ďalšie Q_FULL_P s more=true rozlišujú prázdnu a chýbajúcu vetvu');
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
  const lastOk = c.stat.lastOk;
  await c.pass('soccer|cat/t');
  assert.equal(posts(w).length, 0, 'chýbajúci fixtureList by s rows: 0 zmazal kurzy turnaja');
  assert.equal(c.stat.invalid, 1);
  assert.deepEqual([c.stat.ok, c.stat.fail, c.stat.lastOk], [1, 1, lastOk]);
  resp = () => ({data: {slugTournament: null}});
  assert.equal(await c.pass('soccer|cat/t'), false);
  assert.deepEqual([c.stat.ok, c.stat.fail, c.stat.invalid, c.stat.lastOk], [1, 2, 2, lastOk]);
  assert.equal(c.tours.get('soccer|cat/t').passFail, 2);
  assert.equal(c.blocked(), false);
  resp = () => fxPage([]);                            // prázdny (ale platný) zoznam sa posiela – turnaj nemá zápasy
  await c.pass('soccer|cat/t');
  assert.equal(posts(w).length, 1);
  assert.equal(posts(w)[0].data.rows, 0);
  assert.deepEqual(posts(w)[0].data.fx, []);
  assert.equal(c.tours.get('soccer|cat/t').passFail, 0);
  assert.deepEqual([c.stat.ok, c.stat.fail], [2, 2]);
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
  assert.equal(p[0].data.stake_list_version, 1);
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
  const w = world(() => ({errors: [{message: 'Please try again in a few minutes.'}]}));
  const c = new StakeCollector(w.d);
  assert.equal(await c.discover('soccer'), false);
  assert.deepEqual([c.stat.gql_errors, c.stat.invalid, c.stat.ok, c.stat.fail], [1, 0, 0, 1]);
  assert.equal(c.blocked(), false);
}
{
  let status = 0;
  const w = world(() => ({__raw: {s: status, t: '{"data":null}'}}));
  const c = new StakeCollector(w.d);
  for (let i = 0; i < 7; i++) {
    await c.gql(Q_ESPORTS, {}, 'discovery');
    w.t = Math.max(w.t, c.adaptive.backoff);
    w.plan.at = w.t;
  }
  assert.equal(c.pageFail, 7);
  status = 200;
  await c.gql(Q_ESPORTS, {}, 'discovery');
  status = 0;
  await c.gql(Q_ESPORTS, {}, 'discovery');
  assert.equal(c.pageFail, 1, 'odpoveď bez data prerušila sériu výpadkov karty');
  assert.deepEqual([c.stat.invalid, c.stat.ok, c.stat.fail], [1, 0, 9]);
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

// --- 13. Ani prázdna rezerva pozadia nepredbehne splatný prekryv.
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
  c.fxIndex.set('past', {key: 'soccer|cat/plain', start: w.t - 1, at: 1000});
  const load = c.workload();
  assert.equal(load.fx_overdue, 3);
  assert.equal(load.overlap_overdue, 1);
  assert.equal(load.solo_expired, 1);
  assert.equal(load.started_expired, 1);
  const job = c.pickJob(w.t);
  assert.equal(job.kind, 'pass');
  assert.equal(job.key, 'soccer|cat/scored');
  assert.equal(job.lane, 'refresh');
  c.busy.add('pass:' + job.key);
  assert.equal(c.pickJob(w.t).key, 'soccer|cat/plain');
  c.busy.clear();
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

{
  const w = world(q => isDetail(q) ? {data: {slugFixture: fixture(1, true)}} : fxPage([fixture(1, true)]),
    {stake_workers: 1}, {at: 5000, disabled: []});
  const budget = {keep: 12, bytes: 1024 * 1024};
  const q = w.d.uploadQueue = {...createQueue({...budget, size: 1, now: w.d.now, isStopped: () => true,
    api: async () => ({ok: true, json: async () => ({ok: true, accepted: 1})})}), budget};
  w.d.upload = (item, opts) => opts?.waitForReceipt ? q.receipt(item) : q.up.queue.push(item);
  const c = new StakeCollector(w.d);
  const keys = Array.from({length: 24}, (_, i) => `soccer|cat/t${i}`);
  seed(c, w, keys);
  c.sports.set('soccer', {at: w.t});
  async function burst() {
    await c.schedule();
    for (let i = 0; i < 50 && c.busy.size; i++) await new Promise(resolve => setImmediate(resolve));
    assert.equal(c.busy.size, 0);
  }
  for (let i = 0; i < 10; i++) await burst();
  assert.deepEqual([w.calls.length, q.up.queue.length, q.up.dropped], [6, 6, 0]);
  assert.equal((await c.verifyFixture({fixture_id: '1000001', deadline_at: w.t + 30})).status, 'refreshed');
  assert.equal(q.up.queue.length, 6, 'C4 predbieha bulk aj na prahu');
  await q.flush();
  await burst();
  assert.equal(w.calls.length, 8, 'po uvoľnení sa plánovanie obnoví');
  while (q.up.queue.length) await q.flush();
  q.up.queue.push({data: 'x'.repeat(budget.bytes / 2)});
  await burst();
  assert.equal(w.calls.length, 8, 'samostatný bajtový limit');
  await q.flush();
  await burst();
  assert.equal(q.up.dropped, 0);
  assert.ok(w.calls.length > 8);
  c.stop();
}

{
  const w = world((_, v) => fxPage(v.offset ? [] : Array.from({length: PAGE}, (_, i) => fixture(i))),
    {}, {at: 5000, disabled: []});
  const q = w.d.uploadQueue = {up: {queue: w.sent, bytes: 0}, budget: {keep: 2, bytes: 1000000}};
  const c = new StakeCollector(w.d), key = 'soccer|cat/page';
  seed(c, w, [key]);
  assert.equal(await c.pass(key), false);
  assert.equal(w.calls.length, 1);
  assert.equal(c.tours.get(key).passAt, 0);
  const first = w.sent.pop().data;
  assert.equal(first.more, true);
  w.t++;
  q.budget.keep = 6;
  assert.equal(await c.pass(key), true);
  assert.deepEqual(w.sent.map(it => it.data.page), [0, 1]);
  assert.notEqual(w.sent[0].data.pass, first.pass);
  c.stop();
}

// --- 15. Revalidácia: Gateway rieši fresh_enough pred dispatchom -> aj bez force_fresh vždy čerstvý detail, presný dôkaz slug+id
{
  const uploadOpts = [];
  const w = world((q) => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null));
  w.d.upload = async (item, opts) => { w.sent.push(item); uploadOpts.push(opts); };
  const c = new StakeCollector(w.d);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: w.t});
  const unforced = await c.verifyFixture({fixture_id: '1000001', max_confirmed_age_sec: 15, deadline_at: w.t + 30});
  assert.deepEqual([unforced.ok, unforced.status], [true, 'refreshed']);
  assert.equal(w.calls.length, 1, 'aj bez force_fresh musí každý Gateway verify vykonať čerstvý detail');
  assert.deepEqual(uploadOpts[0], {waitForReceipt: true}, 'detail upload žiada waitForReceipt');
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
  // presný trh aj výber: Gateway už vyhodnotil fresh_enough pred dispatchom -> vždy čerstvý detail
  const exact = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], max_confirmed_age_sec: 15});
  assert.deepEqual([exact.ok, exact.status], [true, 'refreshed']);
  assert.equal(w.calls.length, calls + 1, 'verify vždy vykoná čerstvý detail voči Stake');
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
    const w = world((q) => (isDisc(q) ? discPage([trow('cat', 't')]) : isDetail(q) ? {data: {slugFixture: row}} : fxPage([row])), {}, {at: 5000, disabled: []});
    const c = new StakeCollector(w.d);
    await c.discover('soccer');
    await c.pass('soccer|cat/t');
    const r = await c.verifyFixture({fixture_id: '1000001', market_ids: wantM.map(k => '1000001:' + k), selection_ids: wantS, max_confirmed_age_sec: 15});
    assert.deepEqual([r.ok, r.status], [false, 'not_found'], label + ' nie je ok');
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

// --- 26. Čerstvá cache z prechodu, ale detail trh NEVRÁTI: staré potvrdenie nesmie prejsť (ani bez force_fresh)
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
  assert.deepEqual([prior.ok, prior.status], [false, 'not_found'], 'ani bez force_fresh nesmie cache prechodu nahradiť chýbajúci trh v detaile');
  const r = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], force_fresh: true, deadline_at: w.t + 30});
  assert.deepEqual([r.ok, r.status], [false, 'not_found'], 'trh chýbajúci v čerstvej odpovedi nesmie prejsť zo staršej cache');
  assert.equal(w.calls.filter(x => isDetail(x.query)).length, 2, 'oba verify lístky vykonali cielený detail');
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

// --- 36. Objavovanie je dávka po JEDNOM športe s pauzou: nikdy nevyhladoví prechody turnajov
{
  const sports = ['soccer', 'tennis', 'ice-hockey'];
  const w = world((q) => (isDisc(q) ? discPage([trow('cat', 'x')]) : null), {stake_sports: sports});
  const c = new StakeCollector(w.d);
  await c.discovery();
  const afterFirst = [...c.tours.keys()];
  assert.equal(afterFirst.length, 1, 'jediný šport v jednej dávke objavovania: ' + JSON.stringify(afterFirst));
  assert.equal(afterFirst[0].split('|')[0], 'soccer', 'prvý šport v poradí inventára');
  assert.equal(c.discoveryNeed(w.t), false, 'po dávke objavovania platí medzera (nesmie reťaziť v rade)');
  const jobDuring = c.pickJob(w.t);
  assert.notEqual(jobDuring && jobDuring.kind, 'discovery', 'počas medzery sa discovery nevyberie');
  // medzera je ohraničená (žiadne hladovanie objavovania) a zvyšné športy sa objavia v oddelených dávkach
  let jobs = 1, guard = 0;
  while (!sports.every(s => [...c.tours.keys()].some(k => k.startsWith(s + '|'))) && guard++ < 400) {
    w.t += 1;
    if (c.discoveryNeed(w.t)) { await c.discovery(); jobs++; }
  }
  for (const s of sports) assert.ok([...c.tours.keys()].some(k => k.startsWith(s + '|')), 'objavený aj ' + s);
  assert.equal(jobs, 3, 'tri športy = tri oddelené dávky objavovania: ' + jobs);
  assert.ok(w.t - 5000 < c.discSec / 2, 'celé objavenie stihne zlomok periódy: ' + (w.t - 5000));
  // splatná práca turnaja vyhrá počas medzery: prechod sa naplánuje aj keď discovery mešká
  const w2 = world((q) => (isDisc(q) ? discPage([trow('cat', 'x')]) : null), {stake_sports: ['soccer', 'tennis']});
  const c2 = new StakeCollector(w2.d);
  await c2.discovery();
  const job = c2.pickJob(w2.t);
  assert.equal(job && job.kind, 'pass', 'počas medzery objavovania beží prechod turnaja, nie čakanie');
}

// --- 37. Začatý (live) zápas nikdy netvorí prematch cieľ turnaja: bez neho spadne do pozadia
{
  const w = world(() => null, {stake_disc_sec: 1e9});
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false,
    fixtures: {'1000001': {bookmaker_count: 2, identity_provenance: 'verified_registry'}}}}};
  seed(c, w, ['soccer|cat/t']);
  const overlap = overlapSnapshot(w.plan, 'stake');
  c.tourFx.set('soccer|cat/t', new Set(['1000001']));
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: w.t - 600, at: 1000});
  let ev = c.evalTour('soccer|cat/t', w.t, overlap);
  assert.equal(ev.background, true, 'prekrytý, ale už začatý zápas nesmie zrýchľovať prematch zber');
  assert.equal(ev.minStart, null, 'začatý zápas netvorí horizont turnaja');
  c.tours.get('soccer|cat/t').evalCache = null;
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: w.t + 1800, at: 1000});
  ev = c.evalTour('soccer|cat/t', w.t, overlap);
  assert.equal(ev.background, false, 'nezačatý prekrytý zápas zrýchľuje zber');
  assert.equal(ev.minStart, w.t + 1800);
  // zmiešaný turnaj: horizont a cieľ počíta len nezačatý zápas
  c.tours.get('soccer|cat/t').evalCache = null;
  c.tourFx.set('soccer|cat/t', new Set(['1000001', '1000002']));
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: w.t - 600, at: 1000});
  c.fxIndex.set('1000002', {slug: 'a-b-2', key: 'soccer|cat/t', start: w.t + 5400, at: 1000});
  ev = c.evalTour('soccer|cat/t', w.t, overlap);
  assert.equal(ev.minStart, w.t + 5400, 'minStart berie len nezačaté zápasy');
  // boost začatého zápasu taktiež nezrýchľuje (prematch je pre neho mŕtvy)
  c.tours.get('soccer|cat/t').evalCache = null;
  const boosted = overlapSnapshot({at: 5000, disabled: [], boost: {stake: ['1000001']}}, 'stake');
  c.fxIndex.set('1000002', {slug: 'a-b-2', key: 'soccer|cat/t', start: w.t - 60, at: 1000});
  ev = c.evalTour('soccer|cat/t', w.t, boosted);
  assert.equal(ev.background, true, 'boost na začatý zápas nepatri do prematch plánovania');
}

// --- 38. Fast lane detail, ktorý cieľ nepotvrdí (live/mŕtvy zápas), má ohraničené opakovanie – žiadna slučka
{
  const dead = fixture(1, true, {id: 1000001, slug: 'a-b-1', status: 'live'});
  const w = world((q) => (isDetail(q) ? {data: {slugFixture: dead}} : null), {stake_disc_sec: 1e9});
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {active_arb: true}}}}};
  c.lastProbe = w.t;
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: null, at: 1000});
  const job = c.pickJob(w.t);
  assert.deepEqual([job.kind, job.id], ['detail', '1000001'], 'prekrytý starý zápas dostane fast detail');
  await c.schedule();
  for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r));
  assert.equal(c.stat.fast, 1, 'detail sa vykonal');
  assert.equal(w.calls.filter(x => isDetail(x.query)).length, 1, 'presne jedna požiadavka detailu');
  w.t += 31;                                            // starší než prah fast vrstvy (30 s), live stále
  const again = c.pickJob(w.t);
  assert.notEqual(again && again.kind, 'detail', 'detail, ktorý cieľ nepotvrdil, sa nesmie reťaziť hneď znova');
  // po ohraničenej pauze sa skúša znova (zápas sa mohol vrátiť medzi prematch)
  w.t += 60;
  const later = c.pickJob(w.t);
  assert.deepEqual(later && [later.kind, later.id], ['detail', '1000001'], 'po pauze je opakovanie povolené');
  // úspešný detail pauzu zruší
  const entry = c.fxIndex.get('1000001');
  w.d.evalAsync = async expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    w.calls.push({query: body.query, vars: body.variables, t: w.t});
    if (isDetail(body.query)) return JSON.stringify({s: 200, t: JSON.stringify({data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}})});
    return JSON.stringify({s: 0, e: 'boom'});
  };
  await c.schedule();
  for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r));
  assert.equal(entry.fastFailAt ?? 0, 0, 'úspešný detail zruší backoff');
}

// --- 39. Spravodlivá rotácia objavovania: trvalé zlyhanie prvého športu nezablokuje chvost,
// ani pri pomalom tempe 0.25/s (operátorský strop); prechody sa vkladajú medzi dávky a zlyhanie sa skúša znova
{
  const sports = ['soccer', ...Array.from({length: 20}, (_, i) => 'sport' + String(i).padStart(2, '0'))];
  const w = world((q, v) => {
    if (/sportList/.test(q)) return {data: {sportList: sports.slice(1).map(slug => ({slug}))}};   // chvost objavuje sonda
    if (isDisc(q)) {
      if (v && v.sport === 'soccer') return {data: {slugSport: null}};     // soccer trvale zlyháva
      // dve stránky na šport (plná + chvost): viacpožiadavkové objavovanie ako v produkcii, čas cyklu
      // presiahne periódu – bez spravodlivej rotácie by sa chvost nikdy nedostal na rad
      const full = Array.from({length: DISC_LIMIT}, (_, i) => trow('cat', 'x' + i));
      return discPage((v.offset || 0) === 0 ? full : [trow('cat', 'tail')]);
    }
    return null;
  }, {stake_sports: sports, stake_hard_max_rps: 0.25, stake_initial_rps: 0.25, stake_disc_sec: 120});
  const c = new StakeCollector(w.d);
  assert.equal(c.rate, 0.25, 'operátorský strop 0.25/s platí (inak je test zavádzajúci): ' + c.rate);
  assert.equal(c.discSec, 120);
  const failCalls = () => w.calls.filter(x => isDisc(x.query) && x.vars && x.vars.sport === 'soccer').length;
  const discSeq = () => w.calls.filter(x => isDisc(x.query) && !/sportList/.test(x.query)).map(x => x.vars.sport);
  let passJobs = 0, guard = 0;
  const okDone = () => sports.slice(1).every(s => [...c.tours.keys()].some(k => k.startsWith(s + '|')));
  while (!okDone() && guard++ < 6000) {
    w.t += 0.5;
    if (c.discoveryNeed(w.t) && !c.busy.has('discovery')) { await c.discovery(); continue; }
    const job = c.pickJob(w.t);
    if (job && job.kind === 'pass') passJobs++;
  }
  assert.ok(okDone(), 'všetkých 20 fungujúcich športov sa objaví napriek trvalému zlyhaniu prvého');
  const seq = discSeq();
  assert.equal(seq[0], 'soccer', 'prvý pokus patrí prvému športu inventára');
  assert.ok(new Set(seq.slice(0, 8)).size >= 4, 'pokusy rotujú medzi športmi, nie len prvý: ' + seq.slice(0, 8).join(','));
  const elapsed = w.t - 5000;
  assert.ok(elapsed > c.discSec, 'cyklus 21 športov na 0.25/s je dlhší než perióda – chvost by bez rotácie zahynul: ' + elapsed);
  assert.ok(elapsed < 4 * c.discSec, 'objavenie je ohraničené (žiadne hladovanie objavovania): ' + elapsed);
  assert.ok(passJobs > 0, 'prechody turnajov sa plánovali medzi dávkami objavovania: ' + passJobs);
  // zlyhávajúci šport sa nevzdáva: po rotácii chvostu prichádza na rad znova
  const before = failCalls();
  guard = 0;
  while (failCalls() === before && guard++ < 6000) {
    w.t += 0.5;
    if (c.discoveryNeed(w.t) && !c.busy.has('discovery')) await c.discovery();
  }
  assert.ok(failCalls() > before, 'zlyhávajúci šport sa po kole skúša znova (nie sa vzdáva, ani netíško)');
}

// --- 40. Fast vrstva nikdy nežiada detail začatého zápasu (prematch je mŕtvy, signál mešká)
{
  const w = world((q) => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null), {stake_disc_sec: 1e9});
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {active_arb: true}}}},
    boost: {stake: ['1000001']}};
  c.lastProbe = w.t;
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: w.t - 10, at: 1000});
  const job = c.pickJob(w.t);
  assert.notEqual(job && job.kind, 'detail', 'začatý zápas nedostane fast detail ani pri booste');
  w.t += 40;
  assert.equal(c.pickJob(w.t), null, 'žiadna práca: jediný signál je mŕtvy zápas');
  assert.equal(w.calls.filter(x => isDetail(x.query)).length, 0, 'ani jedna požiadavka detailu');
}

// Výber s n otvorenými natívnymi trhmi (aktívny výber s cenou > 1) pre testy výťažnosti.
const richFixture = (i, markets, opts = {}) => {
  const f = fixture(i, false, opts);
  f.group = [{name: 'main', templates: [{extId: '1', name: 'T', markets: Array.from({length: markets}, (_, k) => ({
    extId: String(k + 1), specifiers: '', status: 'active',
    outcomes: [{extId: String(1000 + k), odds: 2 + k / 10, active: true}]}))}]}];
  return f;
};

// --- 41. Váha výťažnosti: pri zhode meškania vyhrá turnaj s viac potvrditeľnými trhmi na stránku;
// odhad je ohraničený, neznáme sú neutrálne a nikdy neprebijú splatnosť (TTL) ani neprejdený turnaj
{
  const w = world(() => null, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false,
    fixtures: {'1000001': {bookmaker_count: 2, identity_provenance: 'verified_registry'},
      '1000002': {bookmaker_count: 2, identity_provenance: 'verified_registry'}}}}};
  seed(c, w, ['soccer|cat/low', 'soccer|cat/high']);
  c.tourFx.set('soccer|cat/low', new Set(['1000001']));
  c.tourFx.set('soccer|cat/high', new Set(['1000002']));
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/low', start: w.t + 7200, at: w.t, useful: 2});
  c.fxIndex.set('1000002', {slug: 'a-b-2', key: 'soccer|cat/high', start: w.t + 7200, at: w.t, useful: 30});
  for (const k of ['soccer|cat/low', 'soccer|cat/high']) { c.tours.get(k).passAt = w.t - 400; c.tours.get(k).evalCache = null; }
  const job = c.pickJob(w.t);
  assert.equal(job.kind, 'pass');
  assert.equal(job.key, 'soccer|cat/high', 'vyššia výťažnosť na stránku vyhrá pri inak zhodných kandidátoch');
  // ohraničenie: faktor výťažnosti je viazaný (žiadna dominancia mimo meškania)
  const overlap = overlapSnapshot(w.plan, 'stake');
  const evHigh = c.evalTour('soccer|cat/high', w.t, overlap);
  const evLow = c.evalTour('soccer|cat/low', w.t, overlap);
  assert.ok(evHigh.yieldW <= 1.5 && evLow.yieldW >= 0.7, 'váhy ohraničené: ' + JSON.stringify([evHigh.yieldW, evLow.yieldW]));
  assert.equal(evLow.yieldW < evHigh.yieldW, true);
  // neprejdený turnaj (žiadne pozorovanie) vyhrá skóre aj proti vysoko výnosnému – pokrytie má prednosť
  seed(c, w, ['soccer|cat/new']);
  assert.equal(c.pickJob(w.t).key, 'soccer|cat/new', 'neprejdený turnaj nikdy neprehrá proti odhadu výťažnosti');
}
// splatnosť sa výťažnosťou nerozširuje: čerstvý turnaj sa nevyberie, ak ešte nemešká
{
  const w = world(() => null, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false,
    fixtures: {'1000001': {bookmaker_count: 2, identity_provenance: 'verified_registry'}}}}};
  seed(c, w, ['soccer|cat/hot']);
  c.tourFx.set('soccer|cat/hot', new Set(['1000001']));
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/hot', start: w.t + 7200, at: w.t, useful: 30});
  c.tours.get('soccer|cat/hot').passAt = w.t - 10;
  c.tours.get('soccer|cat/hot').evalCache = null;
  assert.equal(c.pickJob(w.t), null, 'čerstvý turnaj nie je splatný ani pri najvyššej výťažnosti');
}

// Nečakaj tri minúty na vzdialenú, ale otvorenú ponuku.
{
  const key = 'soccer|cat/future';
  const w = world(() => fxPage([richFixture(1, 16)]), {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  const c = new StakeCollector(w.d);
  seed(c, w, [key]);
  await c.pass(key);
  w.t += 119;
  assert.equal(c.pickJob(w.t, false), null);
  w.t += 1;
  assert.equal(c.pickJob(w.t, false)?.key, key, 'aj stredne veľký turnaj má dostať pravidelný slot');
}

// Aj riedky blízky turnaj si zachová 30 s cieľ; hustý vzdialený nemusí čakať na voľný slot.
{
  const thin = 'soccer|cat/thin', rich = 'soccer|cat/rich';
  const w = world((_, v) => {
    const f = v.tournament === 'thin' ? richFixture(1, 1) : richFixture(2, 150);
    if (v.tournament === 'thin') f.data.startTime = new Date((w.t + 900) * 1000).toISOString();
    return fxPage([f]);
  }, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  const c = new StakeCollector(w.d);
  seed(c, w, [thin, rich]);
  await c.pass(thin);
  await c.pass(rich);
  w.t += 30;
  assert.equal(c.pickJob(w.t, false)?.key, thin);
  await c.pass(thin);
  w.t += 15;
  assert.equal(c.pickJob(w.t, false)?.key, rich);
}

// Spusti výraz prehliadača aj dekóder vrátane znakov vyžadujúcich escapovanie a chyby v HTTP 200.
{
  const key = 'soccer|cat/escaped';
  const row = fixture(1, true, {name: 'A "B"\\C\nD'});
  let reply = fxPage([row]);
  const w = world(() => null);
  const c = new StakeCollector(w.d);
  seed(c, w, [key]);
  w.d.evalAsync = expr => Function('location', 'fetch', `return ${expr}`)(
    {hostname: 'stake.com'}, async () => new Response(JSON.stringify(reply)));
  assert.equal(await c.pass(key), true);
  assert.equal(posts(w)[0].data.fx[0].name, row.name);
  reply = {errors: [{extensions: {code: 'FORBIDDEN'}}]};
  assert.equal(await c.pass(key), false);
  assert.equal(c.blocked(), true);
}

// Posledné voľné sloty pred termínom: EDF, nie najväčšia stránka. Bez posunu meraného cieľa.
{
  const a = 'soccer|cat/early', b = 'soccer|cat/late';
  const w = world((q, v) => fxPage([richFixture(v.tournament === 'early' ? 1 : 2, 1)]),
    {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  const c = new StakeCollector(w.d);
  seed(c, w, [b, a]);
  await c.pass(a);
  await c.pass(b);
  c.workload();
  for (const [key, lead] of [[a, 1], [b, 2]]) {
    const t = c.tours.get(key);
    t.passAt = w.t - t.evalCache.goal + lead;
  }
  assert.equal(c.workload().overdue, 0);
  assert.equal(c.pickJob(w.t, false), null);
  assert.equal(c.pickJob(w.t)?.key, a);
  c.busy.add('pass:' + a);
  assert.equal(c.pickJob(w.t)?.key, b);
  w.t += 2;
  assert.equal(c.workload().overdue, 2);
}

// Pri voľnej kapacite opätovne potvrď celú výnosnú stránku, ale nikdy nie na úkor splatného pozadia.
{
  const hi = 'soccer|cat/rich', lo = 'soccer|cat/sparse';
  let rows = [richFixture(1, 200), richFixture(2, 200)];
  const w = world((q, v) => isPass(q) && rows ? fxPage(v.tournament === 'rich' ? rows : [richFixture(3, 1)]) : null,
    {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  const c = new StakeCollector(w.d);
  seed(c, w, [hi, lo]);
  await c.pass(hi);
  w.t += 37;
  assert.equal(c.pickJob(w.t)?.key, lo, 'najprv povinné pokrytie aj za jednu cenu');
  await c.pass(lo);
  assert.equal(c.pickJob(w.t, false), null, 'nepridávaj predčasnú prácu do plnej fronty');
  assert.equal(c.pickJob(w.t)?.key, hi, 'voľnú požiadavku dostane stránka so 400 čerstvo doloženými trhmi');
  await c.pass(hi);
  assert.equal(c.pickJob(w.t), null, 'nepotvrdzuj duplicitne práve obnovenú stránku');
  w.t += 45;
  rows = null;
  assert.equal(await c.pass(hi), false);
  w.t += 6;
  assert.equal(c.pickJob(w.t), null, 'chyba stránky nepovoľuje ďalší predčasný pokus ani po odstupe');
  rows = [];
  await c.pass(hi);
  w.t += 45;
  assert.equal(c.pickJob(w.t), null, 'starý inventár po prázdnej stránke nezakladá predčasný prechod');
}

// --- 42. Fast detail vlastného turnaja: ak je turnaj splatný, jednostránkový a viaczápasový,
// vyhrá prechod (za cenu jednej požiadavky potvrdí viac trhov); inak detail; verify sa nemení
{
  const mk = (pagesDone, fxCount) => {
    const w = world((q) => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null), {stake_disc_sec: 1e9});
    const c = new StakeCollector(w.d);
    w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {active_arb: true}}}}};
    c.lastProbe = w.t;
    seed(c, w, ['soccer|cat/t']);
    const ids = Array.from({length: fxCount}, (_, k) => String(1000001 + k));
    c.tourFx.set('soccer|cat/t', new Set(ids));
    ids.forEach((id, k) => c.fxIndex.set(id, {slug: 'a-b-' + (k + 1), key: 'soccer|cat/t', start: w.t + 7200, at: 1000}));
    const t = c.tours.get('soccer|cat/t');
    t.passAt = w.t - 400; t.pagesDone = pagesDone; t.evalCache = null;
    return {w, c};
  };
  {
    const {w, c} = mk(1, 3);
    const job = c.pickJob(w.t);
    assert.deepEqual([job.kind, job.key], ['pass', 'soccer|cat/t'], 'splatný jednostránkový viaczápasový turnaj: prechod namiesto duplicitného detailu');
  }
  {
    const {w, c} = mk(4, 3);
    const job = c.pickJob(w.t);
    assert.deepEqual([job.kind, job.id], ['detail', '1000001'], 'viacstránkový turnaj: cielený detail je lacnejší, ostáva fast');
  }
  {
    const {w, c} = mk(1, 1);
    const job = c.pickJob(w.t);
    assert.deepEqual([job.kind, job.id], ['detail', '1000001'], 'jednozápasový turnaj: detail a prechod potvrdia rovnako – ostáva fast');
  }
  // práve prechádzaný turnaj: žiadny fast detail, ale explicitná revalidácia detail urobí vždy
  {
    const {w, c} = mk(1, 3);
    c.busy.add('pass:soccer|cat/t');
    assert.equal(c.pickJob(w.t), null, 'počas prechodu turnaja sa fast detail neplánuje (duplicitná práca)');
    const r = await c.verifyFixture({fixture_id: '1000001', force_fresh: true, deadline_at: w.t + 30});
    assert.equal(r.status, 'refreshed', 'explicitná revalidácia sa konverziou nikdy nemení');
    assert.ok(w.calls.some(x => isDetail(x.query)), 'verify detail sa vykonal aj počas prechodu turnaja');
  }
}

// --- 43. Turnaj s pretrvávajúcim zlyhaním prvej stránky má rastúci odstup: nemôže vyhladovať ostatné
{
  const w = world((q) => {
    if (isDisc(q)) return discPage([trow('cat', 'dead'), trow('cat', 'live')]);
    if (isPass(q)) {
      return null;
    }
    return null;
  }, {}, {at: 5000, disabled: []});
  // handler podľa premenných: dead turnaj nikdy neodpovie, live odpovie vždy
  w.d.evalAsync = async expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    w.calls.push({query: body.query, vars: body.variables, t: w.t});
    if (isDisc(body.query)) return JSON.stringify({s: 200, t: JSON.stringify(discPage([trow('cat', 'dead'), trow('cat', 'live')]))});
    if (isPass(body.query)) {
      if (body.variables.tournament === 'dead') return JSON.stringify({s: 0, e: 'boom'});
      return JSON.stringify({s: 200, t: JSON.stringify(fxPage([fixture(1, true)]))});
    }
    return JSON.stringify({s: 0, e: 'boom'});
  };
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  c.lastProbe = w.t;                                       // objavovanie hotové, nesmie prebiť prechody
  assert.equal(await c.pass('soccer|cat/dead'), false, 'prvá stránka zlyhala – žiadne použiteľné stránky');
  const t0 = w.t;
  const j1 = c.pickJob(w.t);
  assert.notEqual(j1 && j1.key, 'soccer|cat/dead', 'po zlyhaní prvej stránky je odstup – iný turnaj má prednosť');
  assert.equal(j1 && j1.key, 'soccer|cat/live', 'živý turnaj sa naplánuje namiesto mŕtveho');
  w.t = t0 + 6;
  const j2 = c.pickJob(w.t);
  // po prvej pauze je mŕtvy znova voliteľný len ak je splatnejší; druhé zlyhanie pauzu zdvojnásobí
  assert.equal(j2.key, 'soccer|cat/dead', 'po prvej (krátkej) pauze sa skúša znova');
  assert.equal(await c.pass('soccer|cat/dead'), false);
  w.t += 6;
  const j3 = c.pickJob(w.t);
  assert.notEqual(j3 && j3.key, 'soccer|cat/dead', 'druhé zlyhanie = dvojnásobná pauza, ešte stále odstup');
  w.t += 6;
  assert.equal(c.pickJob(w.t).key, 'soccer|cat/dead', 'po druhej pauze je opäť voliteľný (ohraničené, nie vykázané)');
  // úspech odstup zruší
  await c.pass('soccer|cat/live');
  assert.equal((c.tours.get('soccer|cat/live').passFail || 0), 0, 'úspešný prechod vynuluje počítadlo zlyhaní');
  // konverzia fast detailu na prechod rešpektuje rovnaký odstup – nesmie obísť backoff mŕtveho turnaja
  {
    const w2 = world((q) => (isDisc(q) ? discPage([trow('cat', 'dead')]) : null), {stake_disc_sec: 1e9}, {at: 5000, disabled: []});
    const c2 = new StakeCollector(w2.d);
    await c2.discover('soccer');
    c2.lastProbe = w2.t;
    assert.equal(await c2.pass('soccer|cat/dead'), false, 'prvá stránka zlyhala');
    const t = c2.tours.get('soccer|cat/dead');
    t.pagesDone = 1; t.passAt = w2.t - 400;                 // kedysi úspešný jednostránkový viaczápasový turnaj
    c2.tourFx.set('soccer|cat/dead', new Set(['1000001', '1000002']));
    c2.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/dead', start: w2.t + 7200, at: 1000});
    c2.fxIndex.set('1000002', {slug: 'a-b-2', key: 'soccer|cat/dead', start: w2.t + 7200, at: 1000});
    w2.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {active_arb: true}}}}};
    const job = c2.pickJob(w2.t);
    assert.ok(!(job && job.kind === 'pass'), 'počas odstupu sa fast detail NEkonvertuje na prechod mŕtveho turnaja');
    assert.equal(job && job.kind, 'detail', 'namiesto toho zostáva cielený detail (fast)');
    w2.t += 6;
    const later = c2.pickJob(w2.t);
    assert.deepEqual(later && [later.kind, later.key], ['pass', 'soccer|cat/dead'], 'po odstupe konverzia opäť platí');
  }
}

// --- 44. Rovnaký počet požiadaviek -> viac rozdielnych čerstvých potvrdených trhov (nie len výbery),
// bez odoberania kapacity prekryvom a pri nezmenenom TTL 300 s
{
  // Skutočná nedostatkovosť: 6 chudobných + 1 bohatý turnaj, rozpočet 6 prechodov – slepý výber minie
  // požiadavky na chudobné turnaje, výťažnostný výber obslúži bohatý skôr. Počítajú sa len trhy
  // potvrdené požiadavkami v meranom okne (rec.at), čerstvé v rámci TTL 300 s.
  const LO = Array.from({length: 6}, (_, i) => 'lo' + i);
  const idsOf = key => key === 'hi' ? [1000001, 1000002] : key.startsWith('lo') ? [1000010 + Number(key.slice(2))] : [];
  const run = async blind => {
    const w = world((q, v) => {
      if (isPass(q)) {
        const ids = idsOf(v.tournament);
        return fxPage(ids.map(id => richFixture(id - 1000000, v.tournament === 'hi' ? 10 : 1, {id, slug: 'm-' + id})));
      }
      return null;
    }, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'}, {at: 5000, disabled: []});
    const c = new StakeCollector(w.d);
    assert.equal(c.candidateTtlSec, UNIFIED_MAX_AGE, 'režim unified 300 s');
    if (blind) {
      const orig = c.evalTour.bind(c);
      c.evalTour = (k, n, o) => ({...orig(k, n, o), yieldW: 1});   // slepý variant: bez váhy výťažnosti
    }
    const allIds = ['hi', ...LO].flatMap(idsOf);
    w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false,
      fixtures: Object.fromEntries(allIds.map(id => [String(id), {bookmaker_count: 2, identity_provenance: 'verified_registry'}]))}}};
    c.lastProbe = w.t;
    seed(c, w, [...LO.map(k => 'soccer|cat/' + k), 'soccer|cat/hi', 'soccer|cat/bg']);   // lo pred hi: slepý vezme lo
    // zasiahnutie pozorovaní: každý bodový turnaj dostane jeden skutočný prechod (odhad výťažnosti z neho)
    for (const key of ['soccer|cat/hi', ...LO.map(k => 'soccer|cat/' + k)]) {
      c.tourFx.set(key, new Set(idsOf(key.split('/')[1]).map(String)));
      await c.pass(key);
    }
    await c.pass('soccer|cat/bg');
    const t0 = w.t;
    // zhodné meškanie všetkých turnajov (starý passAt, čerstvé pozorovania trhov)
    for (const key of c.tours.keys()) { c.tours.get(key).passAt = w.t - 400; c.tours.get(key).evalCache = null; }
    // rozpočet: 6 prechodových požiadaviek v meranom okne
    const before = w.calls.filter(x => isPass(x.query)).length;
    let bgPicked = 0;
    while (w.calls.filter(x => isPass(x.query)).length < before + 6) {
      const job = c.pickJob(w.t);
      assert.ok(job && job.kind === 'pass', 'vždy je splatná práca: ' + JSON.stringify(job));
      if (job.key === 'soccer|cat/bg') bgPicked++;
      await c.pass(job.key);
      w.t += 6;                                     // nad rámec minimálneho odstupu RETRY_SEC
    }
    const end = w.t;
    let distinct = 0;
    for (const fx of c.fxIndex.values()) {
      for (const rec of (fx.mk || new Map()).values()) {
        if (rec.conflict || rec.status !== 'active') continue;
        if (rec.at < t0) continue;                              // len potvrdenia z meraného okna (nie priming)
        if (!(end - rec.at <= c.candidateTtlSec)) continue;     // TTL 300 s: len použiteľné potvrdenia
        if (![...rec.sels.values()].some(s => s.active && Number(s.odds) > 1)) continue;
        distinct++;
      }
    }
    return {distinct, bgPicked, w};
  };
  const aware = await run(false);
  const blind = await run(true);
  assert.ok(aware.distinct > blind.distinct, 'rovnaké požiadavky, viac potvrdených trhov: ' + aware.distinct + ' > ' + blind.distinct);
  assert.deepEqual([aware.bgPicked, blind.bgPicked], [0, 0], 'pri splatných prekryvoch nezostala voľná kapacita');
}
// --- 45. Regresia: trimFixture(null), poškodené fixture.group a súbežné 429/403 (nesmie skrátiť blockedUntil ani 2× zrezať tempo)
{
  assert.equal(trimFixture(null).id, null);
  const w = world(() => null, {}, {at: 5000, disabled: []});
  w.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({data: {slugTournament: {fixtureList: [
    {id: 'fx1', slug: 'a-vs-b', status: 'active', data: {__typename: 'SportFixtureDataMatch', startTime: new Date((w.t + 3600) * 1000).toISOString()},
      group: [null, {templates: 'bad'}]},
  ]}}})});
  const c = new StakeCollector(w.d);
  c.tours.set('soccer|uk/epl', {sport: 'soccer', category: 'uk', tournament: 'epl', passAt: 0, pagesDone: 0});
  assert.equal(await c.pass('soccer|uk/epl'), true);

  const resolvers = [];
  const w2 = world(() => null, {stake_rps: 2}, {at: 5000, disabled: []});
  w2.d.evalAsync = () => new Promise(res => resolvers.push(x => res(JSON.stringify(x))));
  const c2 = new StakeCollector(w2.d);
  const rate0 = c2.rate;
  const p1 = c2.gql(Q_DETAIL, {f: 'a'}, 'refresh');
  const p2 = c2.gql(Q_DETAIL, {f: 'b'}, 'refresh');
  await new Promise(r => setImmediate(r));
  resolvers[0]({s: 429, retry: '3600'});
  await p1;
  const until1 = c2.blockedUntil, rate1 = c2.rate;
  assert.ok(until1 >= w2.t + 3600 && rate1 < rate0);
  resolvers[1]({s: 403, retry: null});
  await p2;
  assert.ok(c2.blockedUntil >= until1, 'súbežné 403 nesmie skrátiť dlhší Retry-After z 429');
  assert.equal(c2.rate, rate1, 'súbežné 403 nesmie druhýkrát zrezať tempo');
  assert.equal(w2.sent.filter(x => x.url.endsWith('/__surebet_blocked')).length, 1);
}

// --- 42. Generation-fenced verify poller: Stake posiela generation v ACK, ignoruje cudzie generácie, prijíma 0 a fail-closed bez platnej generácie
{
  const makeHandler = ids => q => {
    if (isDisc(q)) return discPage([trow('cat', 't')]);
    if (isDetail(q)) return {data: {slugFixture: fixture(ids[0], true)}};
    return fxPage(ids.map(i => fixture(i, true)));
  };
  // 42a) Platná kladná generácia: spracuje len lístok s rovnakou generáciou a odošle generation v /api/ingest-verify-result
  {
    const w = world(makeHandler([4, 3]), {}, {at: 5000, disabled: []});
    w.d.generation = 4;
    const c = new StakeCollector(w.d);
    await c.discover('soccer');
    await c.pass('soccer|cat/t');
    const priorCalls = w.calls.length;
    const reported = [];
    const poller = c.attachVerifyPoller(async (path, opts) => {
      if (path.includes('ingest-verify-result')) {
        reported.push({path, body: JSON.parse(opts.body)});
        return {ok: true, text: async () => '{"ok":true}'};
      }
      return {ok: true, text: async () => JSON.stringify({
        by_site: {stake: [3, undefined, 4].map(generation => ({
          request_id: `stake-req-${generation}`, generation, site: 'stake',
          fixture_id: generation === 4 ? '1000004' : '1000003',
          market_ids: [generation === 4 ? '1000004:mkt1' : '1000003:mkt1'], selection_ids: ['1'],
          force_fresh: true, deadline_at: w.t + 10,
        }))},
      })};
    });
    const res = await poller.pollOnce();
    assert.equal(res.handled, 1, 'spracuje sa len lístok aktuálnej generácie Stake');
    assert.equal(reported.length, 1);
    assert.equal(reported[0].body.request_id, 'stake-req-4');
    assert.equal(reported[0].body.generation, 4);
    assert.equal(reported[0].body.ok, true);
    assert.equal(w.calls.length - priorCalls, 1, 'cudzie generácie nesmú míňať Stake GraphQL rozpočet');
  }
  // 42b) Generácia 0 je pre Stake platná serverová generácia (isServerGeneration(0) === true)
  {
    const w = world(makeHandler([10]), {}, {at: 5000, disabled: []});
    w.d.generation = 0;
    const c = new StakeCollector(w.d);
    await c.discover('soccer');
    await c.pass('soccer|cat/t');
    const reported = [];
    const poller = c.attachVerifyPoller(async (path, opts) => {
      if (path.includes('ingest-verify-result')) {
        reported.push(JSON.parse(opts.body));
        return {ok: true, text: async () => '{"ok":true}'};
      }
      return {ok: true, text: async () => JSON.stringify({
        by_site: {stake: [{
          request_id: 'stake-req-0', generation: 0, site: 'stake',
          fixture_id: '1000010', market_ids: ['1000010:mkt1'], selection_ids: ['1'],
          force_fresh: true, deadline_at: w.t + 10,
        }]},
      })};
    });
    const res = await poller.pollOnce();
    assert.equal(res.handled, 1);
    assert.equal(reported.length, 1);
    assert.strictEqual(reported[0].generation, 0);
    assert.equal(reported[0].ok, true);
  }
  // 42c) Chýbajúca, záporná alebo neceločíselná generácia = fail-closed (žiadny poll ani verify)
  for (const badGen of [undefined, null, -1, 1.5, '4']) {
    let polls = 0;
    const w = world(makeHandler([11]), {}, {at: 5000, disabled: []});
    w.d.generation = badGen;
    const c = new StakeCollector(w.d);
    const poller = c.attachVerifyPoller(async () => { polls++; return {ok: true, text: async () => '{}'}; });
    const res = await poller.pollOnce();
    assert.equal(res.polled, false, `neplatná generácia ${String(badGen)} nesmie pollovať verify`);
    assert.equal(polls, 0);
  }
}

// --- 46. C4 verify receipt ordering & fail-closed: execDetail žiada waitForReceipt, pass nie; neúspešný receipt zlyhá verify
{
  const events = [];
  let releaseReceipt;
  const receiptGate = new Promise(res => { releaseReceipt = res; });
  const w = world(q => {
    if (isDisc(q)) return discPage([trow('cat', 't')]);
    if (isDetail(q)) return {data: {slugFixture: fixture(1, true)}};
    return fxPage([fixture(1, true)]);
  }, {}, {at: 5000, disabled: []});
  w.d.upload = async (item, opts) => {
    w.sent.push(item);
    events.push({detail: !!item.data?.detail, opts});
    if (item.data?.detail) return receiptGate;
  };
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  assert.equal(events.length, 1);
  assert.equal(events[0].detail, false);
  assert.equal(events[0].opts, undefined, 'bežný bulk pass upload nesmie blokovať na waitForReceipt');
  let settled = false;
  const p = c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: w.t + 30})
    .then(r => { settled = true; return r; });
  for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r));
  assert.equal(settled, false, 'verifyFixture musí počkať na potvrdenie prijatia bránou pred ACK');
  assert.deepEqual(events[1], {detail: true, opts: {waitForReceipt: true}});
  releaseReceipt(true);
  const okRes = await p;
  assert.deepEqual([okRes.ok, okRes.status], [true, 'refreshed']);

  // Zamietnutý/timeoutovaný receipt (false) = execDetail vráti null, neaktualizuje detailAt, verify zlyhá fail-closed
  const wFail = world(q => (isDetail(q) ? {data: {slugFixture: fixture(1, true)}} : null), {}, {at: 5000, disabled: []});
  wFail.d.upload = async (_item, opts) => { assert.deepEqual(opts, {waitForReceipt: true}); return false; };
  const cFail = new StakeCollector(wFail.d);
  cFail.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: 4000});
  const badRes = await cFail.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: wFail.t + 30});
  assert.deepEqual([badRes.ok, badRes.status], [false, 'fetch_failed']);
  assert.equal(cFail.fxIndex.get('1000001').detailAt, undefined, 'neprijatý upload nesmie nastaviť detailAt');
}

// --- 47. C4 verify coalesced wasBusy join: požiadavka začatá PRED attemptAt nestačí (re-submit čerstvého detailu)
{
  const resolvers = [];
  const w = world(() => null, {}, {at: 5000, disabled: []});
  w.d.evalAsync = expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    w.calls.push({query: body.query, vars: body.variables, t: w.t});
    return new Promise(res => resolvers.push(() => res(JSON.stringify({s: 200, t: JSON.stringify({data: {slugFixture: fixture(1, true)}})}))));
  };
  const c = new StakeCollector(w.d);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: 4000});
  // 1) Prvý detail (napr. fast layer) začne na t=5000
  const firstSub = c.submit('detail:1000001', 'refresh', 10, () => c.execDetail({id: '1000001', slug: 'a-b-1', key: 'soccer|cat/t'}));
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  assert.equal(resolvers.length, 1, 'prvý detail je in-flight');
  // 2) Čas sa posunie na t=5002 a príde verify lístok (attemptAt=5002) -> pripojí sa na busy
  w.t = 5002;
  const verifyP = c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: w.t + 30});
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  // 3) Prvý detail sa dokončí na t=5002.5 (detailEnd=5002.5 >= 5002, ale detailAt=5000 < 5002!)
  w.t = 5002.5;
  resolvers[0]();
  await firstSub.promise;
  // verifyFixture musí po dobehnutí staršieho detailu odoslať vlastný čerstvý detail na t=5002.5!
  for (let i = 0; i < 20 && resolvers.length < 2; i++) await new Promise(r => setTimeout(r, 15));
  assert.equal(resolvers.length, 2, 'join na starší detail (detailAt < attemptAt) musí vyvolať nový execDetail');
  resolvers[1]();
  const vr = await verifyP;
  assert.deepEqual([vr.ok, vr.status, vr.deduplicated], [true, 'refreshed', false]);
  assert.ok(vr.confirmed_at >= 5002, 'potvrdenie musí byť >= attemptAt: ' + vr.confirmed_at);
  assert.equal(w.calls.filter(x => isDetail(x.query)).length, 2);

  // Súbežný detail začatý >= attemptAt, ktorý zlyhá (zápas live), sa nesmie agresívne opakovať
  const resolvers2 = [];
  const w2 = world(() => null, {}, {at: 5000, disabled: []});
  w2.d.evalAsync = expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    w2.calls.push({query: body.query, vars: body.variables, t: w2.t});
    return new Promise(res => resolvers2.push(() => res(JSON.stringify({s: 200, t: JSON.stringify({data: {slugFixture: fixture(1, true, {status: 'live'})}})}))));
  };
  const c2 = new StakeCollector(w2.d);
  c2.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: 4000});
  const pA = c2.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: w2.t + 30});
  const pB = c2.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: w2.t + 30});
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  assert.equal(resolvers2.length, 1);
  resolvers2[0]();
  const [rA, rB] = await Promise.all([pA, pB]);
  assert.equal(rA.ok, false);
  assert.equal(rB.ok, false);
  assert.equal(w2.calls.filter(x => isDetail(x.query)).length, 1, 'zlyhaný detail začatý >= attemptAt sa neopakuje');
}

// --- 48. Nezávislý 1 s verify poller v run(): rýchly dispatch počas pomalého kola, R17b generation fence, čistý stop()
{
  let ticketReady = false;
  const reported = [];
  let pollCount = 0;
  let wakeSleep;
  const w = world(q => (isDetail(q) ? {data: {slugFixture: fixture(1, true)}} : null), {stake_disc_sec: 1e9}, {at: 5000, disabled: []});
  w.d.generation = 7;
  w.d.networkPaced = true;
  w.d.sleep = () => new Promise(res => { wakeSleep = res; });   // simuluje dlhé zablokované hlavné kolo
  w.d.api = async (path, opts) => {
    if (path.includes('ingest-verify-result')) {
      reported.push(JSON.parse(opts.body));
      c.stop();
      if (wakeSleep) wakeSleep();
      return {ok: true, text: async () => '{"ok":true}'};
    }
    pollCount++;
    if (!ticketReady) return {ok: true, text: async () => '{"by_site":{"stake":[]}}'};
    return {ok: true, text: async () => JSON.stringify({
      by_site: {stake: [
        {request_id: 'stale-6', generation: 6, site: 'stake', fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: w.t + 30},
        {request_id: 'live-7', generation: 7, site: 'stake', fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: w.t + 30},
      ]},
    })};
  };
  const c = new StakeCollector(w.d);
  c.lastProbe = w.t;
  c.sports.set('soccer', {at: w.t, esport: false});
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: w.t});
  const tStart = Date.now();
  const runP = c.run(() => false);
  setTimeout(() => { ticketReady = true; }, 150);
  const why = await runP;
  const elapsedMs = Date.now() - tStart;
  assert.equal(why, 'stopped');
  assert.equal(c._verifyTimer, null, 'stop() / finally vyčistí verify interval');
  assert.equal(reported.length, 1, '1 s poller vybavil len lístok svojej generácie počas blokovaného sleepu');
  assert.equal(reported[0].request_id, 'live-7');
  assert.strictEqual(reported[0].generation, 7);
  assert.equal(reported[0].ok, true);
  assert.ok(elapsedMs < 2500, 'verify lístok dorazil cez 1 s interval: ' + elapsedMs + ' ms');
  const pollsAtStop = pollCount;
  await new Promise(r => setTimeout(r, 1100));
  assert.equal(pollCount, pollsAtStop, 'po stop() už nesmie prísť žiadny ďalší verify poll');

  // Neplatná generácia počas run() = 1 s poller fail-closed (žiadny /api/ingest-verify poll)
  let badPolls = 0;
  const wBad = world(() => null, {stake_disc_sec: 1e9}, {at: 5000, disabled: []});
  wBad.d.generation = -1;
  wBad.d.networkPaced = true;
  wBad.d.api = async () => { badPolls++; return {ok: true, text: async () => '{}'}; };
  const cBad = new StakeCollector(wBad.d);
  cBad.lastProbe = wBad.t;
  cBad.sports.set('soccer', {at: wBad.t, esport: false});
  await cBad.run(() => wBad.t > 5000 + 1);
  assert.equal(badPolls, 0, 'neplatná generácia v run() nesmie pollovať verify');
  assert.equal(cBad._verifyTimer, null);
}

// --- 49. SRL regex hygiene: skutočné SRL/simulated sa filtruje, bežné názvy s podreťazcom `srl` nie
{
  const w = world(() => discPage([
    trow('srl-liga', 'playoffs'),
    trow('england', 'premier-league-srl'),
    trow('simulated-reality', 'cup'),
    trow('usrl-cup', 'round-1'),
    trow('cat', 'basrl-open'),
    trow('isrl', 'league'),
  ]));
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  assert.equal(c.stat.filtered_srl, 3, 'SRL a simulated turnaje sa vyfiltrujú');
  assert.deepEqual([...c.tours.keys()].sort(),
    ['soccer|cat/basrl-open', 'soccer|isrl/league', 'soccer|usrl-cup/round-1'],
    'slová s podreťazcom srl (usrl/basrl/isrl) sa nesmú falošne zahodiť');
}

// --- 50. mkeyOf bajtovo zhodné s mapping.py + multi-line trhy nekolidujú + MKEEP=1000 + skutočný konflikt fail-closed
{
  assert.equal(mkeyOf('18', '', '18'), 'mkt18');
  assert.equal(mkeyOf('18', '   ', '18'), 'mkt18');
  assert.equal(mkeyOf('18', null, '18'), 'mkt18');
  assert.equal(mkeyOf('18', 'total=2.5', '18'), 'mkt18:total=2.5');
  assert.equal(mkeyOf('18', '  total=2.5  ', '18'), 'mkt18:total=2.5');
  assert.equal(mkeyOf('18', 'setnr=1|total=9.5', '18'), 'mkt18:setnr=1/total=9.5');
  assert.equal(mkeyOf('7', 'total=2.5', ''), 'tpl7:total=2.5');

  const multi = fixture(1, false);
  multi.group = [
    {name: 'main', templates: [{extId: '18', name: 'Asian Total', markets: [
      {extId: '18', specifiers: 'total=1.5', status: 'active', outcomes: [{extId: '12', odds: 1.35, active: true}, {extId: '13', odds: 3.1, active: true}]},
      {extId: '18', specifiers: 'total=2.5', status: 'active', outcomes: [{extId: '12', odds: 1.9, active: true}, {extId: '13', odds: 1.9, active: true}]},
      {extId: '18', specifiers: 'setnr=1|total=9.5', status: 'active', outcomes: [{extId: '12', odds: 2.0, active: true}, {extId: '13', odds: 1.8, active: true}]},
    ]}]},
    {name: 'goals', templates: [{extId: '18', name: 'Asian Total', markets: [
      {extId: '18', specifiers: 'total=1.5', status: 'active', outcomes: [{extId: '12', odds: 1.35, active: true}, {extId: '13', odds: 3.1, active: true}]},
      {extId: '18', specifiers: 'total=2.5', status: 'active', outcomes: [{extId: '12', odds: 1.9, active: true}, {extId: '13', odds: 1.9, active: true}]},
    ]}]},
  ];
  const w = world(q => (isDisc(q) ? discPage([trow('cat', 't')]) : isDetail(q) ? {data: {slugFixture: multi}} : fxPage([multi])), {}, {at: 5000, disabled: []});
  const c = new StakeCollector(w.d);
  await c.discover('soccer');
  await c.pass('soccer|cat/t');
  const entry = c.fxIndex.get('1000001');
  assert.deepEqual([...entry.mk.keys()].sort(), ['mkt18:setnr=1/total=9.5', 'mkt18:total=1.5', 'mkt18:total=2.5']);
  assert.equal(entry.useful, 3, 'všetky 3 odlišné čiary sú platné (žiadny falošný konflikt)');
  const okLine = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt18:total=2.5'], selection_ids: ['12'], deadline_at: w.t + 30});
  assert.deepEqual([okLine.ok, okLine.status], [true, 'refreshed']);
  const okPipe = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt18:setnr=1/total=9.5'], selection_ids: ['13'], deadline_at: w.t + 30});
  assert.deepEqual([okPipe.ok, okPipe.status], [true, 'refreshed']);
  const badLine = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt18:total=3.5'], selection_ids: ['12'], deadline_at: w.t + 30});
  assert.deepEqual([badLine.ok, badLine.status], [false, 'not_found']);
  const bare = await c.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt18'], selection_ids: ['12'], deadline_at: w.t + 30});
  assert.deepEqual([bare.ok, bare.status], [false, 'not_found'], 'holý kľúč bez špecifikátora nesmie potvrdiť čiarovaný trh');

  // Rovnaký (extId, specifiers) s protichodnou cenou medzi skupinami musí naďalej fail-closed!
  const conflicted = structuredClone(multi);
  conflicted.group[1].templates[0].markets[1].outcomes[0].odds = 2.4;
  const wConf = world(q => (isDisc(q) ? discPage([trow('cat', 't')]) : isDetail(q) ? {data: {slugFixture: conflicted}} : fxPage([conflicted])), {}, {at: 5000, disabled: []});
  const cConf = new StakeCollector(wConf.d);
  await cConf.discover('soccer');
  await cConf.pass('soccer|cat/t');
  assert.equal(cConf.fxIndex.get('1000001').mk.get('mkt18:total=2.5').conflict, true);
  assert.equal(cConf.fxIndex.get('1000001').mk.get('mkt18:total=1.5').conflict, undefined);
  const rBad = await cConf.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt18:total=2.5'], selection_ids: ['12'], deadline_at: wConf.t + 30});
  assert.deepEqual([rBad.ok, rBad.status], [false, 'not_found'], 'konflikt ceny na rovnakom (extId, spec) ostáva fail-closed');
  const rGood = await cConf.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt18:total=1.5'], selection_ids: ['12'], deadline_at: wConf.t + 30});
  assert.deepEqual([rGood.ok, rGood.status], [true, 'refreshed'], 'nekonfliktná súrodenecká čiara ostáva platná');

  // MKEEP = 1000: veľký zápas so 600 trhmi sa neoreže, 1100 sa ohraničí na 1000
  const huge600 = richFixture(1, 600);
  const wBig = world(q => (isDisc(q) ? discPage([trow('cat', 't')]) : fxPage([huge600])), {}, {at: 5000, disabled: []});
  const cBig = new StakeCollector(wBig.d);
  await cBig.discover('soccer');
  await cBig.pass('soccer|cat/t');
  assert.equal(cBig.fxIndex.get('1000001').mk.size, 600, '600 trhov na zápas sa zmestí pod MKEEP=1000');
  cBig.observeRow(cBig.fxIndex.get('1000001'), richFixture(1, 1100), wBig.t + 1);
  assert.equal(cBig.fxIndex.get('1000001').mk.size, 1000, 'pamäť cache trhov je stále zhora ohraničená MKEEP=1000');
}

// --- 51. R20: Option A RTT-scaled workers + explicit stake_workers override + live pool.setMaxWorkers()
// bez prerušenia R17b generation-fenced verifyFixture (generation 0 aj 7, 0 zrušení, 0 HTTP 409)
{
  // 51a) Explicitný stake_workers je záväzný strop (zachováva stake-replay.mjs a unit testy).
  const wExp = world(() => null, {stake_workers: 1, stake_rps: 10});
  const cExp = new StakeCollector(wExp.d);
  cExp.adaptive.current = 10;
  cExp.ewmaRtt = 0.5;
  assert.equal(cExp.workers(), 1, 'explicitný stake_workers=1 sa neprebije Littleho zákonom');

  // 51b) Bez explicitného stake_workers škáluje [central.workers, MAX_WORKERS] podľa tempa a RTT.
  const wDyn = world(() => null, {stake_disc_sec: 1e9});
  const cDyn = new StakeCollector(wDyn.d);
  cDyn.configuredWorkers = 2;
  cDyn.adaptive.current = 1.0; cDyn.ewmaRtt = 0.25;
  assert.equal(cDyn.workers(), 2, 'pri nízkom tempe drží centrálnu podlahu workers=2');
  cDyn.adaptive.current = 7.0; cDyn.ewmaRtt = 0.25;
  assert.equal(cDyn.workers(), 5, 'pri 7 rps a 250 ms RTT škáluje na 5 workerov');
  cDyn.adaptive.current = 10.0; cDyn.ewmaRtt = 0.5;
  assert.equal(cDyn.workers(), 8, 'pri 10 rps a 500 ms RTT škáluje po MAX_WORKERS=8');
  assert.equal(cDyn.adaptive.windowSec, 180, 'R20 ramp window je 180 s');
  // Explicitný adaptive_window_sec z bookmaker-config.mjs (plochý kľúč) prepíše predvolených 180 s.
  const wWin = world(() => null, {
    stake_rate_window_sec: 900,
    bookmakers_central: {authorized_max_rps: 10, technical_max_rps: 10, effective_ceiling_rps: 10, initial_rps: 2, workers: 2, adaptive_window_sec: 300},
  });
  assert.equal(new StakeCollector(wWin.d).adaptive.windowSec, 300, 'central.adaptive_window_sec=300 prepíše predvolených 180 s');

  // 51c) Živá zmena veľkosti poolu (`setMaxWorkers`) uprostred R17b verifyFixture (gen 0 aj 7) nezruší let.
  for (const gen of [0, 7]) {
    let releaseDetail;
    const gate = new Promise(r => { releaseDetail = r; });
    const wLive = world(() => null, {stake_disc_sec: 1e9}, {at: 5000, disabled: []});
    wLive.d.generation = gen;
    wLive.d.evalAsync = expr => {
      const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
      wLive.calls.push({query: body.query, vars: body.variables, t: wLive.t});
      if (isDetail(body.query)) {
        return gate.then(() => JSON.stringify({s: 200, t: JSON.stringify({data: {slugFixture: fixture(1, true)}})}));
      }
      return Promise.resolve(JSON.stringify({s: 200, t: JSON.stringify(fxPage([fixture(1, true)]))}));
    };
    const cLive = new StakeCollector(wLive.d);
    cLive.configuredWorkers = 2;
    cLive.adaptive.current = 2.0;
    cLive.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: 1795542300, at: 4000});
    const poolBefore = cLive.ensurePool();
    assert.equal(poolBefore.status().worker_limit, 2);
    const acked = [];
    const poller = cLive.attachVerifyPoller(async (path, opts) => {
      if (path.includes('ingest-verify-result')) { acked.push(JSON.parse(opts.body)); return {ok: true, text: async () => '{"ok":true}'}; }
      return {ok: true, text: async () => JSON.stringify({by_site: {stake: [{
        request_id: `r20-gen-${gen}`, generation: gen, site: 'stake',
        fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: wLive.t + 30,
      }]}})};
    });
    const pollP = poller.pollOnce();
    for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r));
    // Zvýš tempo a zmeň strop workerov ZA BEHU počas in-flight verifyFixture!
    cLive.adaptive.current = 8.0; cLive.ewmaRtt = 0.35;
    const poolAfter = cLive.ensurePool();
    assert.equal(poolAfter, poolBefore, 'ensurePool() nesmie vymeniť ani zastaviť pool počas behu');
    assert.equal(poolAfter.status().worker_limit, cLive.workers());
    assert.ok(poolAfter.status().worker_limit >= 6);
    releaseDetail();
    const res = await pollP;
    assert.equal(res.handled, 1);
    assert.equal(acked.length, 1);
    assert.strictEqual(acked[0].generation, gen, `R17b generation ${gen} zachovaná bez zrušenia`);
    assert.equal(acked[0].ok, true);
  }
}

// --- 52. R20: fast-lane execDetail NEŽIADA waitForReceipt; verifyFixture ÁNO (vrátane povýšenia aj retry bez receiptu)
{
  // 52a) Fast-lane detail cez schedule() posiela upload bez waitForReceipt (neblokuje Stake workery).
  const uploadLog = [];
  const w = world(q => (isDetail(q) ? {data: {slugFixture: fixture(1, true, {id: 1000001, slug: 'a-b-1'})}} : null), {stake_disc_sec: 1e9});
  w.d.upload = async (item, opts) => { w.sent.push(item); uploadLog.push({detail: !!item.data?.detail, opts}); return opts?.waitForReceipt ? true : undefined; };
  const c = new StakeCollector(w.d);
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {active_arb: true}}}}};
  c.lastProbe = w.t;
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: w.t + 1800, at: 4000});
  await c.schedule();
  for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r));
  assert.equal(c.stat.fast, 1);
  assert.equal(uploadLog.length, 1);
  assert.deepEqual(uploadLog[0], {detail: true, opts: undefined}, 'fast-lane detail nesmie blokovať na waitForReceipt');

  // 52b) Súbežný verifyFixture prichádzajúci počas in-flight fast detailu ho povýši na {waitForReceipt: true} (1 GraphQL let).
  let releaseGql;
  const gqlGate = new Promise(r => { releaseGql = r; });
  const raceOpts = [];
  const wRace = world(() => null, {stake_disc_sec: 1e9});
  wRace.d.evalAsync = expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    wRace.calls.push({query: body.query, vars: body.variables, t: wRace.t});
    return gqlGate.then(() => JSON.stringify({s: 200, t: JSON.stringify({data: {slugFixture: fixture(1, true)}})}));
  };
  wRace.d.upload = async (item, opts) => { wRace.sent.push(item); raceOpts.push(opts); return opts?.waitForReceipt ? true : undefined; };
  const cRace = new StakeCollector(wRace.d);
  cRace.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: wRace.t + 1800, at: 4000});
  const fastSub = cRace.submit('detail:1000001', 'refresh', 10, () => cRace.execDetail({id: '1000001', slug: 'a-b-1', key: 'soccer|cat/t'}));
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  const verifyP = cRace.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: wRace.t + 30});
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  releaseGql();
  const [fRes, vRes] = await Promise.all([fastSub.promise, verifyP]);
  assert.ok(fRes && fRes.receiptConfirmed === true, 'in-flight fast detail povýšený cez verifyWanted');
  assert.deepEqual([vRes.ok, vRes.status], [true, 'refreshed']);
  assert.equal(wRace.calls.length, 1, 'deduplikácia + povýšenie = presne 1 GraphQL požiadavka');
  assert.deepEqual(raceOpts, [{waitForReceipt: true}]);

  // 52c) Ak fast detail už prešiel uploadom BEZ receiptu pred príchodom verify, verify vykoná vlastný detail s waitForReceipt.
  let releaseAsyncUp;
  const upGate = new Promise(r => { releaseAsyncUp = r; });
  const lateOpts = [];
  const wLate = world(q => (isDetail(q) ? {data: {slugFixture: fixture(1, true)}} : null), {stake_disc_sec: 1e9});
  wLate.d.upload = async (item, opts) => {
    wLate.sent.push(item); lateOpts.push(opts);
    if (!opts?.waitForReceipt) { await upGate; return undefined; }
    return true;
  };
  const cLate = new StakeCollector(wLate.d);
  cLate.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/t', start: wLate.t + 1800, at: 4000});
  const fast2 = cLate.submit('detail:1000001', 'refresh', 10, () => cLate.execDetail({id: '1000001', slug: 'a-b-1', key: 'soccer|cat/t'}));
  for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r));
  assert.equal(lateOpts.length, 1);
  assert.equal(lateOpts[0], undefined, 'fast detail už vstúpil do async uploadu bez receiptu');
  const verify2P = cLate.verifyFixture({fixture_id: '1000001', market_ids: ['1000001:mkt1'], selection_ids: ['1'], deadline_at: wLate.t + 30});
  releaseAsyncUp();
  await fast2.promise;
  const v2 = await verify2P;
  assert.deepEqual([v2.ok, v2.status], [true, 'refreshed']);
  assert.equal(wLate.calls.length, 2, 'bez receiptu verify zopakuje vlastný detail s waitForReceipt');
  assert.deepEqual(lateOpts, [undefined, {waitForReceipt: true}]);
}

// --- 53. R20: batch-efektívny preferPass (35 s na 1-stránkovom turnaji), horizontové fast prahy a bestCritical
{
  const w = world(() => null, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  const c = new StakeCollector(w.d);
  // 53a) Jednostránkový viaczápasový turnaj s goal=66 s a vekom 35 s (<goal, >=30 s): preferPass zmení fast na 1 pass().
  w.plan = {at: 5000, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {
    '1000001': {bookmaker_count: 3, identity_provenance: 'verified_registry'},
  }}}};
  seed(c, w, ['soccer|cat/batch']);
  c.tourFx.set('soccer|cat/batch', new Set(['1000001', '1000002', '1000003']));
  c.fxIndex.set('1000001', {slug: 'a-1', key: 'soccer|cat/batch', start: w.t + 1800, at: w.t - 35});
  c.fxIndex.set('1000002', {slug: 'a-2', key: 'soccer|cat/batch', start: w.t + 7200, at: w.t - 35});
  c.fxIndex.set('1000003', {slug: 'a-3', key: 'soccer|cat/batch', start: w.t + 7200, at: w.t - 35});
  const tb = c.tours.get('soccer|cat/batch');
  tb.pagesDone = 1; tb.passAt = w.t - 35; tb.evalCache = null;
  const jBatch = c.pickJob(w.t);
  assert.deepEqual([jBatch.kind, jBatch.key], ['pass', 'soccer|cat/batch'],
    '1-stránkový viaczápasový turnaj na 35 s použije 1 pass() namiesto 1-zápasového fast detailu');

  // 53b) Horizontový prah pre high_overlap (nie active_arb): >6h nečaká 30 s, až 60 s.
  w.t += 2;
  c.tours.clear(); c.tourFx.clear(); c.fxIndex.clear();
  c.fxIndex.set('1000001', {slug: 'far-1', key: 'soccer|cat/multi', start: w.t + 43200, at: w.t - 40});
  assert.equal(c.pickJob(w.t), null, 'high_overlap >6h pri veku 40 s (<60 s) nespúšťa fast detail');
  w.t += 25;
  assert.deepEqual(c.pickJob(w.t), {kind: 'detail', id: '1000001', key: 'soccer|cat/multi', lane: 'fast'},
    'high_overlap >6h po 60 s fast detail spustí');

  const key = 'soccer|cat/multi';
  seed(c, w, [key]);
  c.tourFx.set(key, new Set(['1000001']));
  Object.assign(c.tours.get(key), {passAt: w.t - 62, pagesDone: 1, pageYield: 2});
  assert.equal(c.pickJob(w.t)?.kind, 'detail');
  c.busy.add('detail:1000001');
  assert.equal(c.pickJob(w.t), null, 'druhý worker nesmie súčasne spustiť spare pass');
  c.busy.clear();
  c.tours.get(key).evalCache = null;
  c.fxIndex.get('1000001').start = w.t + 0.1;
  c.workload();
  w.t += 0.2;
  assert.equal(c.pickJob(w.t), null, 'cache horizontu nesmie držať začatú ponuku');
  c.tours.delete(key);
  c.fxIndex.get('1000001').start = w.t + 43200;

  // 53c) Kriticky meškajúci turnaj (bestCritical) má prednosť pred ne-arb high_overlap fast detailom.
  w.t += 2;
  seed(c, w, ['soccer|cat/critical']);
  c.tours.get('soccer|cat/critical').passAt = w.t - 260;
  c.tours.get('soccer|cat/critical').evalCache = null;
  c.tourFx.set('soccer|cat/critical', new Set(['2000001']));
  c.fxIndex.set('2000001', {slug: 'crit-1', key: 'soccer|cat/critical', start: w.t + 7200, at: w.t - 260});
  const jCrit = c.pickJob(w.t);
  assert.deepEqual([jCrit.kind, jCrit.key], ['detail', 'soccer|cat/multi'],
    'ani silno oneskorený sólo turnaj nepredbehne potrebný detail prekryvu');
  c.fxIndex.get('1000001').at = w.t;
  w.t += 2;
  assert.equal(c.pickJob(w.t)?.key, 'soccer|cat/critical', 'voľnú kapacitu dostane sólo turnaj');
}

// --- 54. R20: 197-turnajová post-R19 high-yield (200..500 mk/strana) + 200 ms RTT simulácia +
// event-driven schedule() bez 400 ms medzier + fail-closed 429/403/FORBIDDEN zastavenie refillu
{
  const N = 197;
  const tourKeys = Array.from({length: N}, (_, i) => `soccer|cat/t${i}`);
  let inFlight = 0, maxInFlight = 0;
  const w = world(() => null, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  w.d.networkPaced = true;
  w.d.evalAsync = async expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    const idx = Number((/^t(\d+)$/.exec(body.variables?.tournament || '') || [0, 0])[1]);
    inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise(r => setImmediate(r));
    inFlight--;
    w.calls.push({query: body.query, vars: body.variables, t: w.t});
    // Bohatý post-R19 turnaj: 2 zápasy × 150 trhov = 300 otvorených trhov na stránke (pageYield=300)!
    const f1 = richFixture(idx * 2 + 1, 150, {id: 3000000 + idx * 2, slug: `m-${idx}-a`,
      data: {__typename: 'SportFixtureDataMatch', startTime: new Date((w.t + (idx < 15 ? 1800 : idx < 45 ? 7200 : 120000)) * 1000).toISOString()}});
    const f2 = richFixture(idx * 2 + 2, 150, {id: 3000001 + idx * 2, slug: `m-${idx}-b`,
      data: {__typename: 'SportFixtureDataMatch', startTime: new Date((w.t + (idx < 15 ? 2400 : idx < 45 ? 10800 : 150000)) * 1000).toISOString()}});
    return JSON.stringify({s: 200, t: JSON.stringify(fxPage([f1, f2]))});
  };
  const c = new StakeCollector(w.d);
  c.configuredWorkers = 2;
  c.adaptive.current = 7.0;
  c.adaptive.hard = 10.0;
  c.ewmaRtt = 0.20;
  seed(c, w, tourKeys);
  const t0 = w.t;
  // Každý turnaj inicializujeme starým passAt (po lehote) s vysokým post-R19 pageYield=300.
  for (let i = 0; i < N; i++) {
    const t = c.tours.get(tourKeys[i]);
    t.passAt = t0 - 140 - (i % 120);
    t.pagesDone = 1;
    t.pageYield = 300;
    const f1 = String(3000000 + i * 2), f2 = String(3000001 + i * 2);
    c.tourFx.set(tourKeys[i], new Set([f1, f2]));
    c.fxIndex.set(f1, {slug: `m-${i}-a`, key: tourKeys[i], start: t0 + (i < 15 ? 1800 : i < 45 ? 7200 : 120000), at: t.passAt, useful: 150});
    c.fxIndex.set(f2, {slug: `m-${i}-b`, key: tourKeys[i], start: t0 + (i < 15 ? 2400 : i < 45 ? 10800 : 150000), at: t.passAt, useful: 150});
  }
  const wlBefore = c.workload();
  assert.equal(wlBefore.tours_overdue, N, 'štart: všetkých 197 turnajov po lehote');
  assert.ok(wlBefore.required_rps <= 4.5, 'kapacitná podlaha bgFloor udrží required_rps pod 4.5 rps (bolo ' + wlBefore.required_rps + ')');
  assert.ok(c.workers() >= 4, 'Option A škáluje z workers=2 na >=4 pri 7 rps: ' + c.workers());

  // Spusti runRounds s virtuálnym časom: každá úloha sa hneď dopĺňa event-driven (bez 400 ms diery).
  let sleeps = 0;
  w.d.sleep = async ms => {
    sleeps++;
    w.t += ms / 1000;
    await new Promise(r => setImmediate(r));
  };
  let callsLast = 0;
  const origEval = w.d.evalAsync;
  w.d.evalAsync = async expr => {
    const res = await origEval(expr);
    callsLast++;
    if (callsLast % 7 === 0) w.t += 1.0;        // 7 req/s skutočná priepustnosť
    return res;
  };
  await c.run(() => w.t - t0 >= 75);
  const wlAfter = c.workload();
  assert.ok(maxInFlight >= 4, 'súbežnosť využila RTT-škálovaných workerov: maxInFlight=' + maxInFlight);
  assert.ok(w.calls.length >= 250, 'event-driven schedule() nespí 400 ms medzi úlohami: ' + w.calls.length + ' volaní / ' + sleeps + ' sleeps');
  assert.ok(wlAfter.tours_overdue <= 5, 'fronta po lehote sa odvodnila (z 197 na ' + wlAfter.tours_overdue + ')');
  assert.equal(wlAfter.fx_overdue, 0, 'žiadne vypršané zápasy (>300 s TTL): ' + wlAfter.fx_overdue);

  // Fail-closed: 429 okamžite zastaví event-driven refill (0 ďalších požiadaviek po bloku).
  const wStop = world(() => null, {stake_disc_sec: 1e9});
  let hit429 = 0;
  wStop.d.evalAsync = async () => { hit429++; return JSON.stringify({s: 429, retry: '600'}); };
  const cStop = new StakeCollector(wStop.d);
  seed(cStop, wStop, ['soccer|cat/a', 'soccer|cat/b', 'soccer|cat/c']);
  cStop._running = true;
  await cStop.schedule();
  for (let i = 0; i < 15; i++) await new Promise(r => setImmediate(r));
  const afterBlock = hit429;
  await new Promise(r => setTimeout(r, 20));
  assert.equal(cStop.blocked(), true);
  assert.equal(hit429, afterBlock, 'po 429 event-driven refill nespustí žiadnu ďalšiu požiadavku');
  cStop.stop();
}

// --- 55. AG-REVIEW P1-2: Multi-worker networkPaced=true permit-aborted {s:0} / catch počas 429/backoff
// nesmie otráviť AdaptiveRate (transient/streak), pageFail (teardown karty), stat.requests ani fastFailAt
{
  const pending = [];
  const w = world(() => null, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  w.d.networkPaced = true;
  w.d.generation = 0;
  w.d.evalAsync = expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    w.calls.push({query: body.query, vars: body.variables, t: w.t});
    return new Promise((resolve, reject) => pending.push({body, resolve, reject}));
  };
  const c = new StakeCollector(w.d);
  c.configuredWorkers = 2;
  c.adaptive.current = 10.0;
  c.adaptive.hard = 10.0;
  c.ewmaRtt = 0.5;
  assert.equal(c.workers(), 8, '8 paralelných workerov pre test permit-abort kaskády');
  const tourKeys = Array.from({length: 7}, (_, i) => `soccer|cat/p${i}`);
  seed(c, w, tourKeys);
  c.fxIndex.set('1000001', {slug: 'a-b-1', key: 'soccer|cat/fast', start: w.t + 1800, at: w.t - 100});
  w.plan = {at: w.t, disabled: [], overlap: {stake: {signal_version: 1, stale: false, fixtures: {'1000001': {active_arb: true}}}}};
  // Naplánuj 1 fast detail + 7 prechodov naraz na všetkých 8 workerov.
  await c.schedule();
  for (let i = 0; i < 15 && pending.length < 8; i++) await new Promise(r => setImmediate(r));
  assert.equal(pending.length, 8, 'všetkých 8 workerov je súbežne vo vzduchu (1 fast + 7 pass)');

  // Worker 0 (pass) dostane 429 -> zastaví zdroj aj permit; súrodenci 1..6 dostanú permit-aborted {s:0}, worker 7 throw.
  const firstPass = pending.find(p => isPass(p.body.query));
  const siblings = pending.filter(p => p !== firstPass);
  firstPass.resolve(JSON.stringify({s: 429, retry: '600'}));
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  assert.equal(c.blocked(), true);
  for (let i = 0; i < siblings.length - 1; i++) {
    siblings[i].resolve(JSON.stringify({s: 0, e: 'TypeError: Failed to fetch'}));
  }
  siblings.at(-1).reject(new Error('CDP permit aborted'));
  for (let i = 0; i < 15; i++) await new Promise(r => setImmediate(r));

  assert.equal(c.pageFail, 0, 'permit-aborted {s:0}/catch nesmie zvýšiť pageFail (žiadny falošný teardown karty)');
  assert.equal(c.adaptive.transient, 0, 'permit-aborted {s:0}/catch nesmie otráviť AdaptiveRate.transient');
  assert.equal(c.adaptive.streak, 0, 'permit-aborted {s:0}/catch nesmie otráviť AdaptiveRate.streak');
  assert.equal(c.stat.requests, 1, 'počíta sa iba 1 skutočne odoslaná 429 požiadavka, nie 7 permit-abortov');
  assert.equal(c.stat.lastStatus, 429, 'permit-abort {s:0} nesmie prepísať viditeľný status 429');
  assert.equal(c.fxIndex.get('1000001').fastFailAt, undefined, 'permit-abort nesmie uložiť 60 s fastFailAt');
  assert.ok(tourKeys.every(k => (c.tours.get(k).passFail || 0) === 0), 'permit-abort nesmie pridať passFail');
  // R17b generation=0 verify poller ostáva fail-closed pri blokovanom zdroji.
  let verifyPolls = 0;
  const poller = c.attachVerifyPoller(async () => { verifyPolls++; return {ok: true, text: async () => '{}'}; });
  assert.equal((await poller.pollOnce()).polled, false);
  assert.equal(verifyPolls, 0);

  // Rovnaká ochrana pri 503 + Retry-After (adaptive.paused() === true): súrodenci {s:0} nesmú zvýšiť pageFail ani transient.
  const pend503 = [];
  const w503 = world(() => null, {stake_disc_sec: 1e9, freshness_mode: 'unified_300s'});
  w503.d.networkPaced = true;
  w503.d.evalAsync = expr => {
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    return new Promise(resolve => pend503.push({body, resolve}));
  };
  const c503 = new StakeCollector(w503.d);
  c503.configuredWorkers = 2; c503.adaptive.current = 10.0; c503.adaptive.hard = 10.0; c503.ewmaRtt = 0.5;
  seed(c503, w503, Array.from({length: 4}, (_, i) => `soccer|cat/q${i}`));
  await c503.schedule();
  for (let i = 0; i < 12 && pend503.length < 4; i++) await new Promise(r => setImmediate(r));
  assert.equal(pend503.length, 4);
  pend503[0].resolve(JSON.stringify({s: 503, retry: '60'}));
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  assert.equal(c503.adaptive.paused(), true, '503 Retry-After prepne AdaptiveRate do pauzy');
  for (const p of pend503.slice(1)) p.resolve(JSON.stringify({s: 0, e: 'permit denied'}));
  for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r));
  assert.equal(c503.pageFail, 0, 'počas 503 backoffu permit-abort {s:0} nezvyšuje pageFail');
  assert.equal(c503.adaptive.transient, 0, 'po 503 brake (reset okna) permit-aborty nepridajú transient');
  assert.equal(c503.stat.requests, 1);
  assert.equal(c503.stat.lastStatus, 503);

  // Skutočná sieťová chyba {s:0} MIMO pauzy/zákazu sa naďalej normálne započíta (žiadne oslabenie).
  const wReal = world(() => null, {stake_disc_sec: 1e9});
  wReal.d.networkPaced = true;
  wReal.d.evalAsync = async () => JSON.stringify({s: 0, e: 'network down'});
  const cReal = new StakeCollector(wReal.d);
  assert.equal(await cReal.gql(Q_DETAIL, {f: 'x'}, 'refresh'), null);
  assert.equal(cReal.pageFail, 1, 'skutočné {s:0} mimo pauzy zvyšuje pageFail');
  assert.equal(cReal.adaptive.transient, 1, 'skutočné {s:0} mimo pauzy hlási transient do AdaptiveRate');
  assert.equal(cReal.stat.requests, 1);
}

console.log('stake: všetky testy prešli ✅');
