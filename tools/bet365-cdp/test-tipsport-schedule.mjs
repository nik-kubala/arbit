// Testy plánovacích medzier Tipsportu: strop tempa, úplnosť discovery (stránka vs globál),
// diagnózy pohľadov, férovosť lane-ov, presné pokrytie čakajúceho exact cez knownTargets,
// ohraničenie knownTargets a skórovanie pohľadov. Výhradne syntetické, bez siete/Chrome/času.
import assert from 'node:assert/strict';
import {TipsportCollector, LIST_PATH, VIEW_PATH} from './tipsport.mjs';
import {ViewBook, MatchBook, planNext, pickDetail, pickLane} from './tipsport-plan.mjs';
import {overlapTier, overlapSnapshot} from './overlap.mjs';

// --- syntetické odpovede (štruktúra archívnych v2/offer a v3/matches) ---
const cell = (id, eventId, odd, enabled = true) => ({id, eventId, odd, bettingEnabled: enabled, label: 'X', type: '1'});
const matchRow = (id, cells, extra = {}) => ({id, nameFull: 'A - B', url: '/kurzy/zapas/x/' + id,
  inLive: false, dateClosed: '2026-12-06T18:00:00.000+01:00', participantHome: 'A', participantVisiting: 'B', countEventTables: 12,
  competitionId: 100, competitionAnnualId: 200, oppRows: cells.length ? [{oppsTab: cells}] : [], ...extra});
const tab = (name, view, annuals) => ({name, matchView: view, offerCompetitionAnnuals: annuals});
const annual = matches => ({competitionId: 100, id: 200, name: 'Liga', matches});
const ss = (sid, name, tabs, total) => ({id: {superSportId: sid}, name, ...(total === undefined ? {} : {matchesTotalCount: total}), tabs});
const listPage = (sports, pagination) => ({offerSuperSports: sports, ...(pagination === undefined ? {} : {pagination})});
const sportPage = (matches, total, pagination, sid = 20) =>
  listPage([ss(sid, 'H', [tab('Zápas', 'WINNER_WHOLE_MATCH', [annual(matches)])], total)], pagination);
const detailBody = id => ({match: {id: Number(id), nameFull: 'A - B', dateClosed: '2026-12-06T18:00:00.000+01:00',
  inLive: false, superSportId: 20, competitionId: 100, url: '/kurzy/zapas/x/' + id,
  eventTables: [{id: 't1', name: 'Výsledok', boxes: [{id: 'b1', name: null, cells: [{id: 1001, eventId: 5001, odd: 2.0, active: true}]}]}]}});

// world = atrapa stránky; explicitný offline bookConfig (runtime bez neho zber nespúšťa).
function world(handler, extra = {}) {
  const bookConfig = extra.bookConfig === undefined
    ? {effective_ceiling_rps: 1, initial_rps: 1, workers: 1} : extra.bookConfig;
  const w = {t: 1000, calls: [], sent: [], handler, plan: {at: 1000, wanted: {}, hot: {}}, verify: {}, bookConfig};
  w.d = {
    now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); },
    plan: () => w.plan, verify: () => w.verify, say: () => {}, cfg: {...(extra.cfg || {})}, bookConfig,
    load: () => ({}), save: () => {}, off: () => false,
    uploadVerified: async () => true, verifyResult: async () => true,
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const b = /body: ("(?:[^"\\]|\\.)*")/.exec(expr);
      const body = b ? JSON.parse(JSON.parse(b[1])) : null;
      w.calls.push({path, body, t: w.t});
      const r = w.handler(path, body, w);
      if (typeof r === 'number') return {s: r};
      if (!r) return {s: 503};
      return {s: 200, t: JSON.stringify(r)};
    }};
  return w;
}

// --- 1. strop tempa: výslovný efektívny strop, žiadne zaokrúhľovanie nahor, žiadny 1/s fallback ---
{
  const c = new TipsportCollector(world(() => 404, {bookConfig: {effective_ceiling_rps: 0.3, initial_rps: 0.1, workers: 2}}).d);
  assert.equal(c.hardRps, 0.3, 'efektívny strop je presný');
  assert.equal(c.rate, 0.1);
  assert.equal(c.workers, 2);
  assert.equal(new TipsportCollector(world(() => 404, {bookConfig: {effective_ceiling_rps: 0.08, initial_rps: 0.08}}).d).hardRps,
    0.08, 'nízky strop sa nezaokrúhľuje nahor');
  const missing = new TipsportCollector(world(() => 404, {bookConfig: {initial_rps: 0.5}}).d);
  assert.equal(missing.hardRps, 0, 'chýbajúci efektívny strop pri bookConfig = vypnuté');
  assert.ok(missing.blocked());
  const none = new TipsportCollector(world(() => 404, {bookConfig: null}).d);
  assert.equal(none.hardRps, 0, 'bez bookConfig sa zber nespustí (žiadny 1/s fallback)');
  assert.ok(none.blocked());
  assert.equal(new TipsportCollector(world(() => 404, {bookConfig: {effective_ceiling_rps: 2, workers: 9}}).d).workers, 4, 'workeri ohraničení');
}

{
  const w = world(() => 503);
  const saved = {blockedUntil: w.t + 30, adaptive_rate: {backoff: w.t + 300}};
  w.d.load = () => saved;
  const c = new TipsportCollector(w.d);
  assert.equal(c.state().blocked_for, 300, 'odpočet zahŕňa dlhšiu adaptívnu pauzu');
  w.t += 299;
  await c.step();
  assert.equal(w.calls.length, 0);
  assert.equal(c.blockedUntil - w.t, 1);
  w.t++;
  assert.equal(c.blocked(), false);
  assert.equal(c.state().blocked_for, 0);
  saved.blockedUntil = w.t + 1800;
  assert.equal(new TipsportCollector(w.d).state().blocked_for, 1800, 'kratšia pauza neskráti zákaz');
}

// --- 2. úplnosť discovery: stránka vyčerpaná ≠ globálne úplný pass ---
{
  const w = world(() => sportPage([matchRow(101, [cell(1001, 5001, 1.9)])], 1, {page: 1, nextPage: false}));
  const c = new TipsportCollector(w.d);
  await c.runDiscovery();
  assert.equal(c.discovery.complete, true, 'vyčerpané stránkovanie AJ počty na šport sedia = úplný');
}
{
  // bez metadát sa ďalšia stránka nežiada, ale deklarovaný počet vie úplnosť potvrdiť
  const w = world(() => sportPage([matchRow(101, [cell(1001, 5001, 1.9)])], 1));
  const c = new TipsportCollector(w.d);
  await c.runDiscovery();
  assert.equal(c.discovery.complete, true);
  assert.equal(w.calls.length, 1, 'žiadny špekulatívny ďalší request bez metadát');
}
{
  // nedosiahnutý deklarovaný počet pri chýbajúcich metadátach = neúplný, BEZ ďalšieho requestu
  const w = world(() => sportPage([matchRow(101, [cell(1001, 5001, 1.9)])], 5));
  const c = new TipsportCollector(w.d);
  await c.runDiscovery();
  assert.equal(c.discovery.complete, false);
  assert.ok(c.discovery.partial >= 1);
  assert.equal(w.calls.length, 1, 'chýbajúce metadáta nezakladajú špekulatívny ďalší request');
}
{
  // stránkovanie hovorí koniec, ale šport nemá deklarovaný počet = chýbajúci dôkaz, nie úplné
  const w = world(() => sportPage([matchRow(101, [cell(1001, 5001, 1.9)])], undefined, {page: 1, nextPage: false}));
  const c = new TipsportCollector(w.d);
  await c.runDiscovery();
  assert.equal(c.discovery.complete, false, 'chýbajúci počet na šport nezakladá globálnu úplnosť');
}
{
  // poškodené nextPage: neúplné a bez ďalšieho requestu
  const w = world(() => sportPage([matchRow(101, [cell(1001, 5001, 1.9)])], 1, {page: 1, nextPage: 'áno'}));
  const c = new TipsportCollector(w.d);
  const r = await c.runDiscovery();
  assert.equal(r.malformed, true);
  assert.equal(c.discovery.complete, false);
  assert.equal(w.calls.length, 1);
}
{
  // >8 strán sa doberie (žiadny trvalý strop), ale 60/1e6 sa NEvyhlási za úplné
  let n = 0;
  const w = world(() => sportPage([matchRow(3000 + (++n), [cell(1, 2, 2)])], 10 ** 6, {page: n, nextPage: n < 60}));
  const c = new TipsportCollector(w.d);
  for (let i = 0; i < 70 && w.calls.length < 60; i++) await c.runDiscovery();
  assert.equal(w.calls.length, 60, 'pass prešiel viac než 8 strán');
  assert.equal(c.discovery.complete, false, 'stránka vyčerpaná, ale počty nesedia = neúplné');
  assert.ok(c.discovery.partial >= 1);
}
{
  // stránkovanie vyčerpané AJ deklarovaný počet naplnený = úplný (cez 8 strán)
  let n = 0;
  const w = world(() => sportPage([matchRow(4000 + (++n), [cell(1, 2, 2)])], 60, {page: n, nextPage: n < 60}));
  const c = new TipsportCollector(w.d);
  for (let i = 0; i < 70 && !c.discovery.complete; i++) await c.runDiscovery();
  assert.equal(c.discovery.complete, true);
  assert.equal(c.discovery.capped, 0);
}
{
  // bezpečnostný strop: súvislé nextPage sa nezacyklí a nezostane "úplné"
  let n = 0;
  const w = world(() => sportPage([matchRow(5000 + (++n), [cell(1, 2, 2)])], 10 ** 9, {page: n, nextPage: true}));
  const c = new TipsportCollector(w.d);
  for (let i = 0; i < 700 && !c.discovery.capped; i++) await c.runDiscovery();
  assert.equal(c.discovery.capped, 1);
  assert.equal(c.discovery.complete, false);
}
{
  // nikdy nevyhlási absenciu pre predtým známy šport, ktorý v tomto passe nie je zastúpený
  let body = () => sportPage([matchRow(101, [cell(1001, 5001, 1.9)])], 1, {page: 1, nextPage: false});
  const w = world((...a) => body(...a));
  const c = new TipsportCollector(w.d);
  await c.runDiscovery();
  assert.equal(c.matches.get('101').absent, false);
  w.t += 10;
  body = () => sportPage([matchRow(201, [cell(2002, 5002, 2.1)])], 1, {page: 1, nextPage: false}, 16);
  await c.runDiscovery();
  assert.equal(c.discovery.complete, false, 'chýbajúci známy šport = chýbajúci dôkaz');
  assert.equal(c.matches.get('101').absent, false, 'zápas nevidenej športovej ponuky sa nevyhlasuje za absentný');
}

// --- 3. diagnózy pohľadu: zero vs unsupported vs unparseable vs suspended (a zotavenie) ---
{
  const vb = new ViewBook({zeroStreakLimit: 2, slowFactor: 6, unsupportedFactor: 12});
  vb.begin('Z', 0); vb.finish('Z', 'ok', 0, {rows: 0, cells: 0, openCells: 0});
  vb.begin('Z', 1); vb.finish('Z', 'ok', 1, {rows: 0, cells: 0, openCells: 0});
  vb.begin('U', 0); vb.finish('U', 'http4xx', 0);
  vb.begin('P', 0); vb.finish('P', 'unparseable', 0);
  vb.begin('S', 0); vb.finish('S', 'suspended', 0);
  vb.begin('T', 0); vb.finish('T', 'unavailable', 0);
  const states = ['Z', 'U', 'P', 'S', 'T'].map(v => vb.get(v).state);
  assert.equal(new Set(states).size, states.length, 'päť odlišných diagnóz: ' + states.join(','));
  assert.equal(vb.cadence('U', 180), 180 * 12);
  assert.equal(vb.cadence('P', 180), 180 * 12);
  assert.equal(vb.cadence('S', 180), 180 * 24);
  assert.equal(vb.cadence('T', 180), 360);
  vb.begin('P', 5); vb.finish('P', 'ok', 5, {rows: 3, cells: 4, openCells: 4});
  assert.equal(vb.get('P').state, 'active');
}

// --- 4. férovosť lane-ov: verify (C4) nesmie byť vytlačené férovosťou; discovery/backfill ostávajú férové ---
{
  assert.equal(pickLane({verify: true, discovery: true, view: true, detail: true}, [], {}), 'verify');
  const twelve = Array.from({length: 12}, () => 'verify');
  assert.equal(pickLane({verify: true, discovery: true, view: false, detail: false}, twelve, {}), 'verify',
    'verify má absolútnu prednosť pred discoveryShare');
  assert.equal(pickLane({verify: true, discovery: false, view: false, detail: true}, twelve, {}), 'verify',
    'verify má absolútnu prednosť pred backfillShare');
  assert.equal(pickLane({verify: true, discovery: false, view: false, detail: false}, twelve, {}), 'verify');
  // Bez verify si discovery aj detail (backfillShare) udržia férový podiel pri záplave prioritných pohľadov.
  const counts = {}, hist = [];
  for (let i = 0; i < 48; i++) {
    const lane = pickLane({verify: false, discovery: true, view: true, viewPriority: true, detail: true}, hist, {});
    counts[lane] = (counts[lane] || 0) + 1;
    hist.push(lane);
  }
  assert.ok(counts.discovery >= 3 && counts.detail >= 3,
    'discovery aj backfill dostanú kapacitu pri záplave pohľadov: ' + JSON.stringify(counts));
  // Pohľad bez meraného výnosu / sondy / verify (viewPriority: false) nikdy nepredbehne detail.
  assert.equal(pickLane({verify: false, discovery: false, view: true, viewPriority: false, detail: true}, [], {}), 'detail');
  assert.equal(pickLane({verify: false, discovery: false, view: true, viewPriority: false, detail: false}, [], {}), 'view');
}

// --- 5. vzdialené zápasy (far) sa nezablokujú natrvalo ---
{
  const farJob = {id: 'x', score: 1, tier: 'unmatched', never: false, far: true};
  const histFar = Array.from({length: 20}, () => ({never: false, tier: 'unmatched', far: true}));
  assert.equal(pickDetail([farJob], histFar, {neverShare: 0.25, bgShare: 0.15, farShare: 0.33}).id, 'x',
    'keď ostali len vzdialené, kapacita sa využije, nie trvalé null');
  assert.equal(pickDetail([{...farJob, id: 'f'}, {id: 'n', score: 0.5, tier: 'unmatched', never: false, far: false}],
    histFar, {neverShare: 0.25, bgShare: 0.15, farShare: 0.33}).id, 'n', 'blízky zápas má prednosť pred vzdialeným');
}

// --- 6. presné pokrytie čakajúceho exact cez knownTargets, potom detail fallback ---
const verifyRows = now => ({by_site: {tipsport: [{request_id: 'r1', fixture_id: '101', selection_ids: ['1001'],
  market_ids: ['5001'], deadline_at: now + 60, force_fresh: true}]}});
{
  const handler = (path) => {
    if (path === VIEW_PATH) return listPage([ss(20, 'H', [tab('Zápas', 'V', [annual([matchRow(101, [cell(2001, 6001, 2.0)])])])], 1)]);
    if (path.startsWith('/rest/offer/v3/matches/')) return detailBody('101');
    return sportPage([matchRow(101, [cell(2001, 6001, 2.0)])], 1, {page: 1, nextPage: false});
  };
  const w = world(handler);
  const c = new TipsportCollector(w.d);
  c.views.declare('V', [20], 0);
  c.views.recordTargets('V', 0, [{fixtureId: '101', eventId: '5001', oppId: '1001'}]);   // presná zhoda
  c.matches.observe('101', {sportId: 20, start: w.t + 7200, countTables: 10, detailAt: w.t - 1000}, 0);
  w.verify = verifyRows(w.t);
  await c.step();
  assert.equal(w.calls.at(-1).path, VIEW_PATH, 'prvý krok potvrdzuje exact presne pokrývajúcim pohľadom');
  assert.ok(c.verifyViewTried.has('101'));
  await c.step();
  assert.ok(w.calls.at(-1).path.startsWith('/rest/offer/v3/matches/101'), 'druhý krok padá na detail');
}
{
  // deklarovaný šport bez pozorovaných presných ID nesmie spotrebovať 4s lehotu na pohľad
  const handler = (path) => path.startsWith('/rest/offer/v3/matches/') ? detailBody('101')
    : sportPage([matchRow(101, [cell(2001, 6001, 2.0)])], 1, {page: 1, nextPage: false});
  const w = world(handler);
  const c = new TipsportCollector(w.d);
  c.views.declare('V', [20], 0);                    // deklaruje šport, ale žiadne knownTargets
  c.matches.observe('101', {sportId: 20, start: w.t + 7200, countTables: 10, detailAt: w.t - 1000}, 0);
  w.verify = verifyRows(w.t);
  await c.step();
  assert.ok(w.calls.at(-1).path.startsWith('/rest/offer/v3/matches/101'),
    'nepokrývajúci pohľad sa nevyberie, verify ide na detail');
}
{
  // in-flight pokrývajúci pohľad: neposielaj detail pre ten istý zápas
  const handler = (path) => path.startsWith('/rest/offer/v3/matches/') ? detailBody('101')
    : sportPage([matchRow(101, [cell(2001, 6001, 2.0)])], 1, {page: 1, nextPage: false});
  const w = world(handler);
  const c = new TipsportCollector(w.d);
  c.matches.observe('101', {sportId: 20, start: w.t + 7200, countTables: 10, detailAt: w.t - 1000}, 0);
  w.verify = verifyRows(w.t);
  c.discovery.complete = true; c.discovery.finishedAt = w.t;
  c.views.declare('V', [20], 0);
  c.views.recordTargets('V', 0, [{fixtureId: '101', eventId: '5001', oppId: '1001'}]);
  c.busy.set('view:V', {kind: 'view', startedAt: w.t});
  await c.step();
  assert.equal(w.calls.length, 0, 'in-flight pohľad pokrýva exact: žiadny duplicitný detail');
}

// --- 7. knownTargets ohraničenie a presné pokrývanie kandidáta ---
{
  const vb = new ViewBook({knownTargetsLimit: 100});
  for (let i = 0; i < 250; i++) vb.recordTargets('V', i, [{fixtureId: String(i), eventId: '1', oppId: String(i)}]);
  assert.ok(vb.get('V').knownTargets.size <= 100, 'knownTargets je ohraničené: ' + vb.get('V').knownTargets.size);
  assert.equal(vb.knownTargetsFor('V', '249') !== null, true, 'najnovšie záznamy ostávajú');

  const now = 2000;
  const matches = new MatchBook();
  matches.observe('101', {sportId: 20, start: now + 7200, countTables: 10, detailAt: 0}, now);
  const vbk = new ViewBook({});
  vbk.declare('V', [20], 0);
  vbk.recordTargets('V', now, [{fixtureId: '101', eventId: '777', oppId: '888'}]);
  const targets = new Map([['101', {opps: new Set(['888']), events: new Set(['777']), registeredAt: now}]]);
  const work = planNext({now, matches, views: vbk, discovery: {complete: true, finishedAt: now}, verifyTargets: targets, plan: {at: now}, cfg: {}});
  assert.ok(work.viewJobs.find(v => v.view === 'V').verify.includes('101'), 'presná zhoda event/opp pokrýva');
  const wrong = new Map([['101', {opps: new Set(['1']), events: new Set(['2']), registeredAt: now}]]);
  const work2 = planNext({now, matches, views: vbk, discovery: {complete: true, finishedAt: now}, verifyTargets: wrong, plan: {at: now}, cfg: {}});
  assert.equal(work2.viewJobs.find(v => v.view === 'V').verify.length, 0, 'iné event/opp nepokrýva');
}

// --- 8. skórovanie pohľadov: MERANÝ použiteľný výnos rozhoduje, surové openCells nie ---
{
  const now = 2000;
  const mk = (id, openCells) => {
    const vb = new ViewBook({});
    vb.declare(id, [20], 0);
    vb.get(id).refreshAt = now - 400;
    vb.get(id).completions = 1; vb.get(id).rows = 1; vb.get(id).openCells = openCells; vb.get(id).lastRowsAt = now;
    return vb;
  };
  // A má vysoký surový natívny výnos (200 otvorených buniek), B menší (120) – bez plánovacieho
  // signálu brány ani jeden nemá meraný použiteľný obsah a poradie je neutrálne (žiadna fikcia).
  const vb = mk('A', 200);
  vb.declare('B', [20], 0); vb.get('B').refreshAt = now - 400; vb.get('B').completions = 1; vb.get('B').rows = 1; vb.get('B').openCells = 120; vb.get('B').lastRowsAt = now;  // pod lowYield cadencia by inak nebola splatná
  const nosignal = planNext({now, matches: new MatchBook(), views: vb, discovery: {complete: true, finishedAt: now}, plan: {at: now}, cfg: {}});
  assert.ok(Math.abs(nosignal.viewJobs[0].score - nosignal.viewJobs[1].score) < 1e-9,
    'bez signálu surový počet buniek skóre nerozhoduje: ' + nosignal.viewJobs.map(v => v.score));
  // so signálom: B nesie merané použiteľné bunky (v3), A len surové nepoužiteľné – B je prvý
  // napriek desaťnásobne menšiemu surovému výnosu.
  const planS = {at: now, scheduling: {tipsport: {rows: {}, views: {B: [40, 20, 0], A: [2, 0, 0]}}}};  // A malý nenulový výnos: nie je junk-držaný, ale prehráva
  const work = planNext({now, matches: new MatchBook(), views: vb, discovery: {complete: true, finishedAt: now}, plan: planS, cfg: {}});
  assert.equal(work.viewJobs[0].view, 'B', 'meraný použiteľný výnos poráža vysoký surový natívny výnos');
  assert.ok(work.viewJobs[0].score > work.viewJobs[1].score);
}

// Slabý meraný výnos (0,6) neporazí hot dopyt (4), ale nesmie vylúčiť najstarší pohľad z rezervy.
for (const oldest of ['older', 'lowMeasured']) {
  const w = world(() => listPage([]));
  w.t = w.plan.at = 4000;
  w.plan.hot.tipsport = ['101'];
  const c = new TipsportCollector(w.d);
  c.discovery.complete = true; c.discovery.finishedAt = w.t;
  const seed = (name, at) => {
    c.views.declare(name, [20], at);
    return c.views.finish(name, 'ok', at, {rows: 40, cells: 120, openCells: 120});
  };
  for (let i = 0; i < 6; i++) seed('hot' + i, 3700).coveredMatches.add('101');
  seed('old', 1500);
  seed(oldest, 1200);
  seed('busy', 800);
  c.busy.set('view:busy', {kind: 'view'});
  seed('failed', 500);
  c.views.finish('failed', 'unavailable', 600);
  for (let i = 0; i < 5; i++) await c.step();
  c.views.declare('new', [20], w.t);
  await c.step();
  seed('measured', 3700);
  w.plan.scheduling = {tipsport: {views: {measured: [80, 10, 0], lowMeasured: [1, 0, 0]}}};
  await c.step();
  await c.step();
  assert.deepEqual(w.calls.map(r => r.body.matchViewFilters[0].matchView),
    ['hot0', 'hot1', 'hot2', 'hot3', 'hot4', 'new', 'measured', oldest]);
}

// --- 9. zdieľaný multiplier: skracuje cieľ detailu a váži reálne pokrytie pohľadu ---
{
  const now = 2000;
  const matches = new MatchBook();
  matches.observe('A', {sportId: 20, start: now + 7200, countTables: 10, detailAt: now - 60}, now);
  matches.observe('B', {sportId: 20, start: now + 7200, countTables: 10, detailAt: now - 60}, now);
  const plan = {at: now, overlap: {tipsport: {signal_version: 5, stale: false, fixtures: {
    A: {bookmaker_count: 2, multiplier: 0.5}}}}};
  const work = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan, cfg: {}});
  const ids = work.detailJobs.map(j => j.id);
  assert.ok(ids.includes('A'), 'multiplier 0.5 skráti cieľ: zápas je splatný pri rovnakom veku');
  assert.ok(!ids.includes('B'), 'bez multiplieru rovnaký vek ešte splatný nie je');

  const vi = new ViewBook({});
  const tried = (id, covered) => { const v = vi.get(id); vi.declare(id, [20], 0); v.refreshAt = now - 400; v.completions = 1; v.lastRowsAt = now; v.coveredMatches = new Set(covered); };
  tried('V1', ['A']); tried('V2', ['B']);
  const workV = planNext({now, matches: new MatchBook(), views: vi, discovery: {complete: true, finishedAt: now}, plan, cfg: {}});
  assert.equal(workV.viewJobs[0].view, 'V1', 'reálne pokrytie overeného zápasu (multiplier 0.5) vyhráva nad pokrytím bez dopytu');
}

// --- 10. ViewBook: closed/shape/active, last-open oddelené od dokončenia, výnos z poslednej odpovede ---
{
  const vb = new ViewBook({zeroStreakLimit: 2});
  vb.begin('C', 0); vb.finish('C', 'ok', 0, {rows: 3, cells: 3, openCells: 0});
  assert.equal(vb.get('C').state, 'closed', 'riadky so všetkým zatvoreným = closed');
  assert.equal(vb.cadence('C', 180), 180 * vb.slowFactor, 'closed ide do diagnosticky pomalej kadencie');
  vb.begin('H', 0); vb.finish('H', 'ok', 0, {rows: 0, cells: 0, openCells: 0, shapeMissing: true});
  assert.equal(vb.get('H').state, 'shape', 'chýbajúca žiadaná záložka/štruktúra = shape');
  vb.begin('O', 0); vb.finish('O', 'ok', 0, {rows: 2, cells: 2, openCells: 2});
  assert.equal(vb.get('O').state, 'active');
  assert.equal(vb.get('O').lastOpenAt, 0);
  const sum = vb.summary(10);
  assert.equal(sum.O.last_open_age, 10);
  assert.equal(sum.C.last_open_age, null, 'pohľad bez otvorenej bunky má last_open_age null');
  vb.begin('O', 20); vb.finish('O', 'ok', 20, {rows: 4, cells: 4, openCells: 4});
  assert.equal(vb.get('O').rows, 4, 'výnos je z poslednej odpovede, nie kumulatívny');
}

// --- 11. zdieľané overlap skórovanie (reálny overlap.mjs) ---
{
  const snap = overlapSnapshot({overlap: {tipsport: {signal_version: 2, fixtures: {
    a: {bookmaker_count: 3, confidence: 'verified', identity_provenance: 'verified_anchor'},
    b: {bookmaker_count: 2, identity_provenance: 'verified_registry'}}}}}, 'tipsport');
  assert.equal(overlapTier(snap, 'a'), 'high_overlap');
  assert.equal(overlapTier(snap, 'b'), 'overlap');
  assert.equal(overlapTier(snap, 'z'), 'unmatched');
}

console.log('tipsport-schedule: všetky testy prešli');
