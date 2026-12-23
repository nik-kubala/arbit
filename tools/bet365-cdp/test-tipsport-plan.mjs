// Čisté testy plánovača Tipsportu bez kolektora: bunky, katalóg, kompletnosť passu,
// pohľady (zero/unsupported/unavailable), priority a férové rezervy. Bez siete aj času systému.
import assert from 'node:assert/strict';
import {parseStart, listScan, detailScan, scanForConfirmation as scanAt, catalogueOf, looksSrl} from './tipsport-cells.mjs';
import {MatchBook, ViewBook, planNext, pickDetail, ingestList, ingestDetail, reconcileViews, targetFor} from './tipsport-plan.mjs';
import {VerifyRegistry, parseVerifyRow} from './tipsport-verify.mjs';
// scanForConfirmation teraz vyžaduje epoch; test pracuje s pevným fiktívnym časom
const scanForConfirmation = (data, kind, ...args) =>
  scanAt(kind === 'detail' ? detailScan(data) : listScan(data).matches, kind, ...args, 100);

// --- tvorcovia realistických odpovedí (štruktúra z archívnych v2/offer a v3/matches záznamov) ---
const cell = (id, eventId, odd, enabled = true) => ({id, eventId, label: 'X', type: '1', odd, bettingEnabled: enabled, dateClosed: '2026-12-06T18:00:00.000+01:00'});
const matchRow = (id, cells, extra = {}) => ({id, nameFull: 'A - B', url: '/kurzy/zapas/x/' + id, dateClosed: '2026-12-06T18:00:00.000+01:00',
  inLive: false, participantHome: 'A', participantVisiting: 'B', countEventTables: 12, competitionId: 100, competitionAnnualId: 200,
  oppRows: cells.length ? [{oppsTab: cells}] : [], ...extra});
const tab = (name, view, annuals, subTabs = []) => ({name, matchView: view, config: {}, offerCompetitionAnnuals: annuals, subTabs});
const annual = (matches, headers = ['1', '10', '0', '02', '2']) => [{competitionId: 100, id: 200, name: 'Liga', matches, oppHeaders: headers}];
const ss = (superSportId, name, tabs, total) => ({id: {superSportId}, name, matchesTotalCount: total, selectedTabName: 'ZÁPAS', hiddenTabs: false, tabs});
const listPage = (sports, pagination = {page: 1, nextPage: false, limit: 3000, offset: 0, prevPage: false}) =>
  ({contentTitle: 'Kurzy', incrementalOffer: false, matchesHash: 1, pagination, offerSuperSports: sports});
const detailBody = (id, tables) => ({match: {id: Number(id), nameFull: 'A - B', dateClosed: '2026-12-06T18:00:00.000+01:00',
  inLive: false, superSportId: 20, competitionId: 100, url: '/kurzy/zapas/x/' + id, eventTables: tables,
  eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: tables.map(t => String(t.id))}]}});
const detailTable = (name, cells) => ({id: 't-' + name, name, boxes: [{id: 'b1', name: null, cells}]});
const dCell = (id, eventId, odd, active = true) => ({id, name: 'A', active, winning: false, odd, eventId, oppNumber: '1', dateClosed: '2026-12-06T18:00:00.000+01:00'});

// --- parseStart ---
assert.equal(parseStart('2026-12-06T18:00:00.000+01:00'), Date.parse('2026-12-06T18:00:00.000+01:00') / 1000);
const winter = parseStart('2026-01-15T18:00:00');
assert.equal(winter, Date.UTC(2026, 0, 15, 17, 0, 0) / 1000, 'zimný čas bez posunu = UTC+1');
const summer = parseStart('2026-07-15T18:00:00');
assert.equal(summer, Date.UTC(2026, 6, 15, 16, 0, 0) / 1000, 'letný čas bez posunu = UTC+2');
assert.equal(parseStart('nieco'), null);
assert.equal(parseStart(null), null);

// --- listScan / catalogueOf ---
const page1 = listPage([
  ss(20, 'Hádzaná', [tab('Zápas', 'WINNER_WHOLE_MATCH', annual([matchRow(101, [cell(1001, 5001, 1.9), cell(1002, 5002, 3.4)])])),
    tab('Počet gólov', 'ASIAN_TOTAL_25', [], [tab('2.5', 'ASIAN_TOTAL_25', []), tab('3.5', 'ASIAN_TOTAL_35', [])])], 21),
  ss(16, 'Futbal', [tab('Zápas', 'WINNER_WHOLE_MATCH', annual([matchRow(102, [cell(1003, 5003, 2.1)])]))], 100),
]);
const scan = listScan(page1);
assert.equal(scan.matches.length, 2);
assert.equal(scan.pagination.nextPage, false);
assert.equal(scan.cells, 3);
assert.equal(scan.openCells, 3);
const cat = catalogueOf(page1);
assert.deepEqual([...cat.get(20).views].sort(), ['ASIAN_TOTAL_25', 'ASIAN_TOTAL_35', 'WINNER_WHOLE_MATCH'], 'pohľady vrátane subzáložiek');
assert.equal(cat.get(16).declaredTotal, 100);

// --- scanForConfirmation: presné ID, otvorený stav, autoritatívna absencia len detail ---
const det = detailBody(101, [detailTable('Výsledok zápasu', [dCell(1001, 5001, 1.9), dCell(1002, 5002, 0, false)])]);
det.match.eventTableGroups = [{groupId: 'GROUP_ALL', tableIds: det.match.eventTables.map(t => t.id)}];
let sc = scanForConfirmation(det, 'detail', 101, ['1001'], []);
assert.equal(sc.selections.get('1001'), 'open', 'aktívna bunka s kurzom potvrdzuje');
sc = scanForConfirmation(det, 'detail', 101, ['1002'], []);
assert.equal(sc.selections.get('1002'), 'closed', 'neaktívna bunka = zamknutá');
sc = scanForConfirmation(det, 'detail', 101, ['9999'], []);
assert.equal(sc.selections.get('9999'), 'absent');
assert.equal(sc.authoritativeAbsence, true, 'detail je úplná množina');
sc = scanForConfirmation(det, 'detail', 999, ['1001'], []);
assert.equal(sc.found, false, 'iný zápas sa ignoruje');
sc = scanForConfirmation(page1, 'list', 101, ['1001'], ['5001']);
assert.equal(sc.selections.get('1001'), 'open');
assert.equal(sc.markets.get('5001'), 'open');
assert.equal(sc.authoritativeAbsence, false, 'zoznam nikdy nedokazuje absenciu');
const disabledCell = listPage([ss(20, 'Hádzaná', [tab('Zápas', 'WINNER_WHOLE_MATCH', annual([matchRow(101, [cell(1001, 5001, 1.9, false)])]))], 1)]);
sc = scanForConfirmation(disabledCell, 'list', 101, ['1001'], []);
assert.equal(sc.selections.get('1001'), 'closed', 'bettingEnabled false = zamknuté');
const oddOne = listPage([ss(20, 'Hádzaná', [tab('Zápas', 'WINNER_WHOLE_MATCH', annual([matchRow(101, [cell(1001, 5001, 1.0)])]))], 1)]);
sc = scanForConfirmation(oddOne, 'list', 101, ['1001'], []);
assert.equal(sc.selections.get('1001'), 'closed', 'kurz 1.0 nie je ponuka');

// --- detailScan ---
const ds = detailScan(det);
assert.equal(ds.id, '101');
assert.equal(ds.cells.length, 2);
assert.equal(ds.superSportId, 20);
assert.ok(ds.start > 0);
assert.equal(detailScan({}), null);
assert.equal(detailScan({match: {id: 5}}).cells.length, 0);

// --- SRL filter ---
assert.ok(looksSrl('Futbal SRL', null));
assert.ok(looksSrl(null, 'Simulated Reality League'));
assert.ok(!looksSrl('Hádzaná', 'A - B'));

// --- VerifyRegistry ---
const row = parseVerifyRow({request_id: 'r1', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001'], deadline_at: 104, force_fresh: true}, 100);
assert.equal(row.fixtureId, '101');
assert.deepEqual(row.selectionIds, ['1001']);
assert.equal(parseVerifyRow({request_id: 'r2', fixture_id: 'abc', deadline_at: 1}, 100), null, 'nečíselný zápas nie je natívna úloha');
const reg = new VerifyRegistry();
reg.sync([{request_id: 'r1', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001'], deadline_at: 104, force_fresh: true},
  {request_id: 'r2', fixture_id: '101', market_ids: [], selection_ids: ['1002'], deadline_at: 105}], 100);
assert.equal(reg.size, 2);
assert.deepEqual([...reg.pendingFixtures().keys()], ['101'], 'zlúčenie podľa zápasu');
// oba riadky potvrdené z jednej odpovede: r1 trh aj výber otvorené, r2 zamknutý výber = záporný dôkaz z detailu
const rows = reg.pendingFixtures().get('101');
let ev = reg.evaluate(scanForConfirmation(det, 'detail', 101, ['1001', '1002'], ['5001']), rows, 101);
assert.deepEqual(ev.confirmed.map(r => r.requestId), ['r1']);
assert.deepEqual(ev.negative.map(x => x.row.requestId), ['r2']);
// fragment zoznamu nikdy neurobí záporný dôkaz
ev = reg.evaluate(scanForConfirmation(page1, 'list', 101, ['9998', '9999'], ['9997']), rows, 101);
assert.equal(ev.negative.length, 0);
assert.equal(ev.confirmed.length, 0);
// drop pri zmiznutí z plánu brány (timeout/zásah iného kanálu vlastní brána)
reg.sync([], 102);
assert.equal(reg.size, 0);
assert.equal(reg.stats.dropped, 2);

// --- ViewBook stavy ---
const vb = new ViewBook({zeroStreakLimit: 3, slowFactor: 6, unsupportedFactor: 12});
vb.declare('WINNER_WHOLE_MATCH', [20], 100);
for (let i = 0; i < 3; i++) { vb.begin('WINNER_WHOLE_MATCH', 100 + i); vb.finish('WINNER_WHOLE_MATCH', 'ok', 100 + i, {rows: 0, cells: 0, openCells: 0}); }
assert.equal(vb.get('WINNER_WHOLE_MATCH').state, 'zero', 'opakovaná prázdna odpoveď = zero diagnóza');
assert.equal(vb.cadence('WINNER_WHOLE_MATCH', 180), 1080, 'zero ide do pomalej kadencie');
vb.begin('WINNER_WHOLE_MATCH', 200);
vb.finish('WINNER_WHOLE_MATCH', 'ok', 200, {rows: 5, cells: 10, openCells: 8});
assert.equal(vb.get('WINNER_WHOLE_MATCH').state, 'active', 'riadky resetujú zero');
// malý pohľad (prod 7. 12.: 20 z 53 pohľadov pod 100 bunkami = 38 % pohľadových požiadaviek, 1,9 % otvorených buniek) sa obnovuje úmerne zriedkavejšie
assert.equal(vb.cadence('WINNER_WHOLE_MATCH', 180), 180 * 6, '8 buniek: strop slowFactor');
vb.begin('WINNER_WHOLE_MATCH', 210); vb.finish('WINNER_WHOLE_MATCH', 'ok', 210, {rows: 25, cells: 50, openCells: 50});
assert.equal(vb.cadence('WINNER_WHOLE_MATCH', 180), 360, '50 buniek: 2× (100/50)');
vb.begin('WINNER_WHOLE_MATCH', 220); vb.finish('WINNER_WHOLE_MATCH', 'ok', 220, {rows: 300, cells: 600, openCells: 600});
assert.equal(vb.cadence('WINNER_WHOLE_MATCH', 180), 180, 'výnosný pohľad drží základnú kadenciu');
vb.begin('X', 100); vb.finish('X', 'http4xx', 100);
assert.equal(vb.get('X').state, 'unsupported');
assert.equal(vb.cadence('X', 180), 2160, 'unsupported ešte pomalšie');
vb.begin('Y', 100); vb.finish('Y', 'unavailable', 100);
assert.equal(vb.get('Y').state, 'unavailable', 'transportná chyba je tretia, oddelená diagnóza');
assert.notEqual(vb.get('Y').state, vb.get('X').state);
// riadky v odpovedi ohlásia recovery aj zo unsupported
vb.begin('X', 200); vb.finish('X', 'ok', 200, {rows: 2, cells: 4, openCells: 4});
assert.equal(vb.get('X').state, 'active');
// reconcile po úplnom passe: nedeklarovaný pohľad -> unsupported, nie vymazanie
vb.declare('GONE', [20], 100);
vb.get('GONE').declaredSports.clear();
reconcileViews(vb, 300);
assert.equal(vb.get('GONE').state, 'unsupported');

// --- MatchBook + ingestList ---
const mb = new MatchBook();
const views = new ViewBook({});
const catalogue = {sports: new Map()};
const ing = ingestList(scan, 1000, mb, views, catalogue, {complete: false});
assert.equal(ing.stats.matches, 2);
assert.equal(ing.stats.matchesNew, 2);
assert.equal(mb.get('101').start, Date.UTC(2026, 11, 6, 17, 0, 0) / 1000, '18:00+01:00 v zime? december je zima: UTC+1');
assert.equal(mb.get('101').countTables, 12);
assert.ok(views.get('WINNER_WHOLE_MATCH').declaredSports.has(20));
assert.ok(catalogue.sports.get(20).declaredTotal === 21);
// detail zápasu aktualizuje vek
ingestDetail(detailScan(detailBody(101, [detailTable('T', [dCell(1, 2, 2)])])), 1100, mb);
assert.equal(mb.get('101').detailAt, 1100);
// reappear po absencii ju zruší
mb.observe('101', {absent: true}, 1200);
ingestList(scan, 1300, mb, views, catalogue, {complete: false});
assert.equal(mb.get('101').absent, false);

// --- planNext priority ---
const now = 2000;
const future = now + 7200;                       // štart o 2 h -> cieľ 120 s
const mkMatch = (mbb, id, patch) => mbb.observe(id, {sportId: 20, start: future, countTables: 10, ...patch}, now);
const mb2 = new MatchBook();
mkMatch(mb2, '1', {detailAt: now - 500});        // staré, unmatched
mkMatch(mb2, '2', {detailAt: now - 500});        // staré, overlap
mkMatch(mb2, '3', {});                           // nikdy nečítané
mkMatch(mb2, '4', {detailAt: now - 10});         // čerstvé
mkMatch(mb2, '5', {detailAt: now - 500, countTables: 1});   // jediná tabuľka: detail sa neplánuje
mkMatch(mb2, '6', {detailAt: now - 500, srl: true});
mkMatch(mb2, '7', {detailAt: now - 500, absent: true});
const plan = {at: now, overlap: {tipsport: {signal_version: 3, stale: false, fixtures: {
  '2': {bookmaker_count: 2, identity_confidence: 0.9, identity_provenance: 'verified_anchor', compatible_market_families: 4, active_arb_candidate: false},
}}}};
const work = planNext({now, matches: mb2, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan, cfg: {}});
const ids = work.detailJobs.map(j => j.id);
assert.ok(!ids.includes('4'), 'čerstvý detail nie je splatný');
assert.ok(!ids.includes('6') && !ids.includes('7'), 'SRL/absent sa neplánujú');
assert.ok(ids.includes('1') && ids.includes('2') && ids.includes('3') && ids.includes('5'),
  'všetky budúce zápasy vrátane jedinej tabuľky ostávajú spôsobilé');
const j1 = work.detailJobs.find(j => j.id === '1'), j2 = work.detailJobs.find(j => j.id === '2');
assert.equal(j2.tier, 'overlap');
assert.equal(j1.tier, 'unmatched');
assert.ok(j2.score > j1.score, 'prekrytý zápas má vyššiu prioritu pri rovnakom veku');

// overlap tier multiplikátory cieľa: overlap (bc=2) = 0.7, aktívny kandidát = 0.35
const plan2 = {at: now, overlap: {tipsport: {signal_version: 4, fixtures: {
  '2': {bookmaker_count: 2, active_arb_candidate: true}}}}};
const work2 = planNext({now, matches: mb2, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan: plan2, cfg: {}});
assert.equal(work2.detailJobs.find(j => j.id === '2').tier, 'active_arb');
// stale signál = žiadne boosty
const plan3 = {at: now, overlap: {tipsport: {signal_version: 0, stale: true, fixtures: {}}}};
const work3 = planNext({now, matches: mb2, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan: plan3, cfg: {}});
assert.equal(work3.detailJobs.find(j => j.id === '2').tier, 'unmatched');

// --- pickDetail rezervy ---
const jobs = [
  {id: 'a', score: 10, tier: 'overlap', never: false, far: false},
  {id: 'b', score: 9, tier: 'overlap', never: false, far: false},
  {id: 'c', score: 1, tier: 'unmatched', never: true, far: false},
  {id: 'd', score: 0.5, tier: 'unmatched', never: false, far: true}];
// bez histórie: never rezerva vyhrá
assert.equal(pickDetail(jobs, [], {neverShare: 0.25, bgShare: 0.15, farShare: 0.33}).id, 'c');
// história plná never: ďalej unmatched (c je never+unmatched; berie sa najlepší unmatched)
const histN = Array.from({length: 20}, () => ({never: true, tier: 'overlap', far: false}));
const pickU = pickDetail(jobs.filter(j => j.id !== 'c' && !j.far), histN, {neverShare: 0.25, bgShare: 0.15, farShare: 0.33});
assert.equal(pickU.id, 'a', 'po naplnení rezerv ide najlepšie skóre');
// far lane nemá trvalé null: pri len vzdialených sa kapacita využije
const histFar = Array.from({length: 20}, () => ({never: false, tier: 'unmatched', far: true}));
assert.equal(pickDetail([{id: 'x', score: 1, tier: 'unmatched', never: false, far: true}], histFar,
  {neverShare: 0.25, bgShare: 0.15, farShare: 0.33}).id, 'x', 'len vzdialené: vyberie sa, nie null');

// --- targetFor (60/120/600/1800 s do 1/3/12/48 h) ---
assert.equal(targetFor(1800), 60);
assert.equal(targetFor(7200), 120);
assert.equal(targetFor(21600), 600);
assert.equal(targetFor(86400), 1800);
assert.equal(targetFor(200000), 3600);

// --- views vo výbere práce: len deklarované, poradie podľa dopytu ---
const vb2 = new ViewBook({});
vb2.declare('WINNER_WHOLE_MATCH', [20], now - 400);
vb2.get('WINNER_WHOLE_MATCH').refreshAt = now - 400;
vb2.declare('ASIAN_TOTAL_25', [20], now - 400);
vb2.get('ASIAN_TOTAL_25').refreshAt = now - 400;
vb2.get('GHOST').declaredSports.clear();        // nedeklarovaný: nikdy sa nežiada
const mb3 = new MatchBook();
mkMatch(mb3, '1', {detailAt: now, sportId: 20});
const workV = planNext({now, matches: mb3, views: vb2, discovery: {complete: true, finishedAt: now}, plan, cfg: {viewSec: 180}});
const vids = workV.viewJobs.map(v => v.view);
assert.ok(!vids.includes('GHOST'), 'nedeklarovaný pohľad sa nežiada');
assert.ok(vids.includes('WINNER_WHOLE_MATCH') && vids.includes('ASIAN_TOTAL_25'));
// tried pohľad s reálnym pokrytím overeného zápasu predchádza neznámy prázdny pohľad
const zeroV = new ViewBook({});
zeroV.declare('WINNER_WHOLE_MATCH', [20], now - 400);
zeroV.get('WINNER_WHOLE_MATCH').refreshAt = now - 400;
zeroV.get('WINNER_WHOLE_MATCH').completions = 1;
zeroV.get('WINNER_WHOLE_MATCH').lastRowsAt = now;
zeroV.get('WINNER_WHOLE_MATCH').coveredMatches = new Set(['2']);   // '2' je overený overlap zápas plánu
zeroV.declare('EMPTY_VIEW', [16], now - 400);
zeroV.get('EMPTY_VIEW').refreshAt = now - 4000;     // zero kadencia je pomalá: musí byť dávno splatný
zeroV.get('EMPTY_VIEW').state = 'zero';
const workZ = planNext({now, matches: mb3, views: zeroV, discovery: {complete: true, finishedAt: now}, plan, cfg: {viewSec: 180}});
assert.equal(workZ.viewJobs[0].view, 'EMPTY_VIEW', 'rezerva: nikdy nedokončený deklarovaný pohľad ide prvý raz');
// po prvej dokončenej odpovedi (aj prázdnej) rezerva zaniká a súťaží len meraná hodnota
zeroV.get('EMPTY_VIEW').completions = 1;
const workZ2 = planNext({now, matches: mb3, views: zeroV, discovery: {complete: true, finishedAt: now}, plan, cfg: {viewSec: 180}});
assert.ok(workZ2.viewJobs[0].score > workZ2.viewJobs[1].score, 'pohľad s reálnym pokrytím overeného zápasu má vyššie skóre');
assert.ok(workZ2.viewJobs[0].view === 'WINNER_WHOLE_MATCH', 'po rezerve pokrývajúci pohľad vyhráva meraným dopytom');

// --- nový zber s veľkým nečítaným zostatkom nesmie vyhladovať zmeškané blízke zápasy (prod 7. 12.: 3–12 h p50 1 809 s) ---
{
  const t0 = 1e6, mb = new MatchBook(), hist = [];
  for (let i = 0; i < 10; i++) mb.observe('n' + i, {start: t0 + 3600 * (3.5 + i * 0.8), detailAt: t0 - 1800}, t0);   // 3,5–10,7 h: cieľ 600 s, 3× zmeškané
  for (let i = 0; i < 200; i++) mb.observe('f' + i, {start: t0 + 3600 * (12 + i * 0.1)}, t0);             // nikdy nečítané
  const picks = [];
  for (let k = 0; k < 20; k++) {
    const w = planNext({now: t0, matches: mb, views: new ViewBook(), discovery: {complete: true, finishedAt: t0}});
    const j = pickDetail(w.detailJobs, hist, w.shares);
    hist.push({never: j.never, tier: j.tier, far: j.far});
    picks.push(j.id);
    mb.get(j.id).detailAt = t0;
  }
  assert.equal(picks.filter(id => id[0] === 'n').length, 10, 'všetky zmeškané blízke zápasy v prvých 20 detailoch: ' + picks);
  assert.ok(picks.filter(id => id[0] === 'f').length >= 5, 'dopĺňanie nečítaných pokračuje (neverShare)');
}

// Čerstvá hlavička a nula klasifikovaných kľúčov nesmú schovať staré natívne ceny.
{
  const mb = new MatchBook(), t = 100000;
  for (const id of ['near', 'thin', 'rich']) mb.observe(id, {
    start: t + (id === 'near' ? 1000 : 80000), detailAt: t - 10000,
  }, t);
  const p = {at: t, scheduling: {tipsport: {rows: {near: [0,0,0,null,0,0]},
    native_due: {thin: [t - 8000, 1], rich: [t - 7000, 50]}}}};
  const args = {now: t, matches: mb, views: new ViewBook(), budgetRps: 0.02, cfg: {detailCycleSec: 60},
    discovery: {complete: true, finishedAt: t}, plan: p};
  const w = planNext(args);
  assert.equal(w.detailBudget.cap, 1);
  assert.equal(pickDetail(w.detailJobs, [], w.shares).id, 'rich');
  assert.equal(pickDetail(w.detailJobs, [{nativeRepair: true}], w.shares).id, 'near');
  mb.get('rich').detailAt = t - 1;
  assert.equal(pickDetail(planNext(args).detailJobs, [], w.shares).id, 'thin');
  mb.get('thin').detailBackoffUntil = t + 60;
  assert.equal(pickDetail(planNext(args).detailJobs, [], w.shares).id, 'near');
}

// Čerstvé zoznamy neobnovia detail. Mimo pracovnej množiny musí rotovať aj zápas
// bez native_due, nie znovu tá istá dlžná cena pred termínom ďalšieho detailu.
{
  const t = 100000, matches = new MatchBook();
  const add = (id, patch) => matches.observe(id, {start: t + 200000, ...patch}, t - 5000);
  add('near', {start: t + 600, detailAt: t - 500});
  add('debt', {detailAt: t - 400});
  add('due', {detailAt: t - 3600});
  add('first', {});
  add('blocked', {detailBackoffUntil: t + 10});
  add('gone', {absent: true});
  add('started', {start: t - 1});
  add('live', {inLive: true});
  add('404', {});
  const plan = {at: t, scheduling: {tipsport: {rows: {near: [1,0,0,t + 120,0]}, native_due: {debt: [t - 400, 40]}}}};
  const args = {now: t, matches, plan, notFoundIds: new Set(['404']), views: new ViewBook(),
    budgetRps: 0.02, cfg: {detailCycleSec: 60}, discovery: {complete: true, finishedAt: t}};
  const pick = (history = []) => {
    const w = planNext(args);
    return pickDetail(w.detailJobs, history, w.shares);
  };
  assert.equal(planNext(args).detailBudget.cap, 1);
  const debt = pick();
  assert.equal(debt.id, 'debt');
  assert.equal(pick([debt]).id, 'near', 'rotácia chvosta nesmie prevziať celý rozpočet');
  const rotation = [debt, {}, {}, {}, debt, {}, {}, {}, debt, {}, {}, {}, {}];
  assert.equal(pick(rotation).id, 'first', 'pri trvalom dlhu nesmie vyhladovať prvé čítanie');
  matches.get('first').detailAt = t;
  assert.equal(pick(rotation).id, 'due');
  matches.get('due').detailAt = t - 3599;
  assert.equal(pick(rotation).id, 'debt');
  add('unknown', {start: null, detailAt: t - 1800});
  assert.equal(pick(rotation).id, 'unknown');
  plan.at -= 61;
  assert.equal(pick().id, 'near');
}
// Vlna blízkych štartov > kapacita. Riedky detail za hranicou musí prežiť aj
// pri jedinom mieste, permanentnej rotácii, vyššom dlhu a bohatých ďalekých.
for (const cap of [1, 10]) {
  const t = 100000, matches = new MatchBook(), rows = {}, native_due = {};
  const plan = {at: t, scheduling: {tipsport: {rows, native_due}}};
  const args = {now: t, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: t},
    budgetRps: (cap + .1) / 60 + 1 / 60, cfg: {detailCycleSec: 60}, plan};
  for (let i = 0; i < 20; i++) {
    matches.observe(i, {start: t + 300 + i, detailCells: 2, detailAt: t - 200}, t);
    rows[i] = [2,0,0,t + 100,0];
  }
  for (const [id, lead] of [['rich', 200000], ['stranded', 20000], ['bulk', 300000]]) {
    matches.observe(id, {start: t + lead, detailCells: id === 'rich' ? 100 : 1,
      detailAt: t - (id === 'bulk' ? 50000 : 400)}, t);
    rows[id] = [1,0,0,t + 120,0];
  }
  native_due.stranded = [t - 400, 40];
  matches.observe('thin', {start: t + 1800, detailAt: t - 270, detailCells: 1}, t);
  const pick = () => {
    const w = planNext(args);
    assert.equal(w.detailBudget.cap, cap);
    return pickDetail(w.detailJobs, [], w.shares);
  };
  for (const lead of [0, 1, 60]) {
    rows.thin = [1,1,0,t + lead,1];
    assert.equal(pick().id, 'thin');
  }
  rows.thin = [1,1,0,t + 61,1];
  assert.equal(pick().id, 'stranded');
  matches.get('thin').detailBackoffUntil = t + 60;
  rows.thin[3] = t + 10;
  assert.equal(pick().id, 'stranded');
}
// Pri reštarte nemáme lokálnu veľkosť detailu, ale brána už vidí natívny dlh.
{
  const t = 100000, matches = new MatchBook(), rows = {};
  for (const [i, id] of ['near', 'other', 'debt'].entries()) {
    matches.observe(id, {start: t + 20000 * (i + 1), detailAt: t - 900}, t);
    rows[id] = [0,0,0,null,0];
  }
  const plan = {at: t, scheduling: {tipsport: {rows, native_due: {debt: [t - 600, 100]}}}};
  const w = planNext({now: t, matches, views: new ViewBook(), plan, budgetRps: .02,
    discovery: {complete: true, finishedAt: t}});
  assert.equal(w.detailBudget.cap, 2);
  assert.ok(w.detailJobs.some(j => j.id === 'debt' && !j.nativeRepair));
}
// Presný prienik pohľadu s detailom mení iba odhad dodatočného výnosu.
{
  const t = 100000, matches = new MatchBook(), views = new ViewBook();
  const scan = detailScan(detailBody(42, [detailTable('B', [dCell(1, 7, 2), dCell(2, 7, 3)])]));
  ingestDetail(scan, t, matches, 2);
  const observe = (at, cells) => ingestList(listScan(listPage([ss(1, 'Šport', [
    tab('Z', 'WINNER', annual([matchRow(42, cells)]))], 1)])), at, matches, views, {sports: new Map()}, {complete: false});
  observe(t - 1, [cell(1, 7, 2)]);
  observe(t + 1, [cell(1, 8, 2), cell(2, 7, 3, false)]);
  const m = matches.get(42);
  assert.equal(m.remainingDetail.size, 2);
  observe(t + 2, [cell(1, 7, 3)]);
  assert.deepEqual([...m.remainingDetail], [[2, 7]]);
  assert.equal(m.detailAt, t);
  for (const patch of [{eventTableGroups: []}, {countEventTables: 2}]) {
    const partial = detailScan({match: {...scan.match, ...patch}});
    assert.equal(ingestDetail(partial, t + 3, matches, 2), null);
    assert.deepEqual([...m.remainingDetail], [[2, 7]]);
    assert.equal(m.detailAt, t);
  }
  observe(t + 3, [cell(2, 7, 4)]);
  assert.equal(m.remainingDetail.size, 0);
  ingestDetail(scan, t + 4, matches, 2);
  assert.equal(m.remainingDetail.size, 2);
}
// Zaplnený rozpočet: krátky horizont nesmie spotrebovať všetky sloty opakovaním.
{
  const t = 100000, matches = new MatchBook(), rows = {};
  for (let i = 0; i < 80; i++) {
    matches.observe(i, {start: t + 900 + i, detailAt: t - 65, detailCells: 1}, t);
    rows[i] = [1, 0, 0, t + 235, 0];
  }
  rows.rich = [1, 1, 0, t + 20, 1];
  matches.observe('rich', {start: t + 15000, detailAt: t - 280, detailCells: 100}, t);
  const plan = {at: t, hot: {tipsport: ['0']}, scheduling: {tipsport: {rows, native_due: {}}}};
  const work = () => planNext({now: t, matches, plan, budgetRps: 0.3, views: new ViewBook(),
    discovery: {complete: true, finishedAt: t}});
  assert.deepEqual(work().detailJobs.map(j => j.id).sort(), ['0', 'rich']);
  matches.get('rich').detailBackoffUntil = t + 1;
  assert.deepEqual(work().detailJobs.map(j => j.id), ['0']);
  ingestDetail({id: 'rich', tables: 1, cells: []}, t - 400, matches);
  assert.equal(matches.get('rich').detailAt, t - 280);
  assert.equal(matches.get('rich').detailCells, 100);
  plan.at -= 61;
  assert.ok(!work().detailJobs.some(j => j.id === 'rich'));
}
// Prednosť poslednej hodiny musí skončiť, keď vzdialený detail čaká o viac než 60 s dlhšie.
{
  const near = {id: 'N', startIn: 100, cls: 0, admittedAge: 190};
  const far = {id: 'F', startIn: 200000, far: true, cls: 0, admittedAge: 220};
  assert.equal(pickDetail([far, near], [], {}).id, 'N');
  far.admittedAge = 260;
  assert.equal(pickDetail([near, far], [], {}).id, 'F');
}
// Tri miesta: husté D/E nesmú odsunúť posledný oprávnený prvý detail.
for (const missing of [false, true]) {
  const t = 100000, matches = new MatchBook(), rows = {};
  for (const [i, id] of [...'ABCDE'].entries()) {
    const read = 'ADE'.includes(id);
    matches.observe(id, {start: t + 2000 * (i + 1), countTables: 2,
      detailAt: read ? t - 400 : null, detailCells: read ? i * 100 + 1 : null}, t);
    if (!missing || id !== 'B') rows[id] = [1, 0, 0, null, 0];
  }
  const plan = {at: t, scheduling: {tipsport: {rows}}};
  const w = planNext({now: t, matches, plan, budgetRps: 0.032, views: new ViewBook(),
    discovery: {complete: true, finishedAt: t}});
  assert.equal(w.detailBudget.cap, 3);
  assert.equal(pickDetail(w.detailJobs, [], w.shares).id, missing ? 'C' : 'B');
  assert.ok(w.detailJobs.some(j => j.id === 'E'));
}
console.log('tipsport-plan: všetky testy prešli');
