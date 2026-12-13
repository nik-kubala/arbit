// C4 presnosť a bezpečnosť žiadostí: presná trojica zápas/trh/výber, príznak ponuky + kurz,
// čas začiatku odpovede voči registrácii, prijatá snímka brány pred úspechom, prehodnotená lehota,
// čiastočný detail nikdy neodstraňuje. Bez siete a bez Chrome.
import assert from 'node:assert/strict';
import {scanForConfirmation as scanAt, listScan, detailScan, detailCompleteness} from './tipsport-cells.mjs';
const clock = Date.parse('2026-12-05T00:00:00Z') / 1000;
const scanForConfirmation = (data, kind, ...args) =>
  scanAt(kind === 'detail' ? detailScan(data) : listScan(data).matches, kind, ...args, clock);
import {VerifyRegistry, parseVerifyRow} from './tipsport-verify.mjs';
import {TipsportCollector, fetchExpression, TIPSPORT_ORIGIN, VIEW_PATH} from './tipsport.mjs';

// --- tvorcovia odpovedí ---
const cell = (id, eventId, odd, active = true) => ({id, eventId, odd, active, oppNumber: '1'});
const dTable = (id, cells) => ({id, name: 'T' + id, boxes: [{id: 'b1', name: null, cells}]});
const body = (id, tables, {groups = 'auto', countEventTables} = {}) => ({match: {
  id: Number(id), inLive: false, nameFull: 'A - B', dateClosed: '2026-12-06T18:00:00.000+01:00', superSportId: 20, competitionId: 100,
  eventTables: tables,
  ...(groups === 'auto' ? {eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: tables.map(t => t.id)}]}
    : groups ? {eventTableGroups: groups} : {}),
  ...(countEventTables !== undefined ? {countEventTables} : {})}});
const good = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])]);

// --- príznak ponuky a kurz: chýbajúci active NIE je ponuka; kurz 1.0 nie je ponuka; ID musia byť kladné ---
assert.equal(scanForConfirmation(body(101, [dTable('t1', [{id: 1001, eventId: 5001, odd: 1.9, oppNumber: '1'}])]), 'detail', '101', ['1001'], []).selections.get('1001'), 'closed',
  'chýbajúci active nesmie znamenať ponuku');
assert.equal(scanForConfirmation(body(101, [dTable('t1', [cell(1001, 5001, 1.0)])]), 'detail', '101', ['1001'], []).selections.get('1001'), 'closed',
  'kurz 1.0 nie je ponuka');
{
  const sc = scanForConfirmation(body(101, [dTable('t1', [cell(0, 5001, 2.0), cell(1002, 0, 2.0)])]), 'detail', '101', ['0', '1002'], []);
  assert.equal(sc.selections.get('0'), 'absent', 'nulové oppId nie je dôkaz');
  assert.equal(sc.selections.get('1002'), 'absent', 'nulové eventId nie je dôkaz');
}

// --- presná trojica: výber z iného trhu toho istého zápasu nepotvrdzuje ani trh neotvára ---
{
  const sc = scanForConfirmation(good, 'detail', '101', ['1001'], ['5002']);
  assert.equal(sc.selections.get('1001'), 'open');
  assert.equal(sc.cellEvents.get('1001'), '5001');
  const reg = new VerifyRegistry();
  reg.sync([{request_id: 'x', fixture_id: '101', market_ids: ['5002'], selection_ids: ['1001'], deadline_at: 200}], 100);
  const ev = reg.evaluate(sc, reg.pendingFixtures().get('101'), 110, 105);
  assert.equal(ev.confirmed.length, 0, 'výber pod iným trhom nepotvrdzuje');
  assert.deepEqual(ev.negative.map(x => x.row.requestId), ['x'], 'úplný detail: výber mimo žiadaného trhu = zápor');
}

// --- úplný detail: trh otvorený, výber chýba -> zápor (nie „open") ---
{
  const reg = new VerifyRegistry();
  reg.sync([{request_id: 'r1', fixture_id: '101', market_ids: ['5001'], selection_ids: ['99999999999'], deadline_at: 200}], 100);
  const ev = reg.evaluate(scanForConfirmation(good, 'detail', '101', ['99999999999'], ['5001']), reg.pendingFixtures().get('101'), 110, 105);
  assert.deepEqual(ev.negative.map(x => x.row.requestId), ['r1']);
  assert.equal(ev.open.length, 0);
}

// --- pozitív potvrdí len úplná zhoda trhu aj výberu ---
{
  const reg = new VerifyRegistry();
  reg.sync([{request_id: 'p', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001'], deadline_at: 200}], 100);
  const ev = reg.evaluate(scanForConfirmation(good, 'detail', '101', ['1001'], ['5001']), reg.pendingFixtures().get('101'), 110, 105);
  assert.deepEqual(ev.confirmed.map(r => r.requestId), ['p']);
}

// --- odpoveď začatá PRED registráciou nesmie tvoriť verdikt (opakovaný/starý detail) ---
{
  const reg = new VerifyRegistry();
  reg.sync([{request_id: 'old', fixture_id: '101', market_ids: ['5001'], selection_ids: ['99999999999'], deadline_at: 200}], 100);
  const ev = reg.evaluate(scanForConfirmation(good, 'detail', '101', ['99999999999'], ['5001']), reg.pendingFixtures().get('101'), 110, 99);
  assert.equal(ev.negative.length, 0, 'stará odpoveď neodmieta');
  assert.equal(ev.open.length, 1);
}

// --- žiadna vymyslená lehota: riadok bez deadline_at nie je natívna úloha ---
assert.equal(parseVerifyRow({request_id: 'r', fixture_id: '101', deadline_at: 5}, 100).deadlineAt, 5);
assert.equal(parseVerifyRow({request_id: 'r', fixture_id: '101'}, 100), null, 'bez deadline_at sa lehota nevymýšľa');

// --- čiastočný detail nikdy neodstraňuje; úplný áno (GROUP_ALL ⊆ eventTables, countEventTables) ---
{
  const partial = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])], {groups: null});
  assert.equal(detailCompleteness(partial.match).reason, 'group_all_missing');
  assert.equal(scanForConfirmation(partial, 'detail', '101', ['9999'], []).authoritativeAbsence, false);
  const shortfall = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])], {countEventTables: 5});
  assert.equal(detailCompleteness(shortfall.match).reason, 'count_shortfall');
  assert.equal(scanForConfirmation(shortfall, 'detail', '101', ['9999'], []).authoritativeAbsence, false);
  const missingTable = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])], {groups: [{groupId: 'GROUP_ALL', tableIds: ['t1', 'gone']}]});
  assert.equal(detailCompleteness(missingTable.match).reason, 'group_all_missing_tables');
  assert.equal(scanForConfirmation(missingTable, 'detail', '101', ['9999'], []).authoritativeAbsence, false);
  assert.equal(scanForConfirmation(good, 'detail', '101', ['9999'], []).authoritativeAbsence, true, 'úplný detail je autorita');
  assert.equal(scanForConfirmation(good, 'list', '101', ['9999'], []).authoritativeAbsence, false, 'zoznam nie je autorita');
}

// Neznámy, nejednoznačný alebo už uplynutý štart nesmie potvrdiť PREMATCH cenu.
{
  const badDate = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])]);
  badDate.match.dateClosed = 'nie-datum';
  assert.equal(detailScan(badDate).start, null);
  assert.equal(scanForConfirmation(badDate, 'detail', '101', ['1001'], []).found, false);
  for (const date of ['2026-12-06T18:00:00', '2026-12-05T00:00:00Z']) {
    badDate.match.dateClosed = date;
    assert.equal(scanForConfirmation(badDate, 'detail', '101', ['1001'], []).found, false);
  }
}

// --- pôvod a presmerovanie: presná origin aj port/schéma, redirect:error ---
{
  const e = fetchExpression('/x', null);
  assert.ok(e.includes(JSON.stringify(TIPSPORT_ORIGIN)) && e.includes('location.origin !=='));
  assert.ok(e.includes("redirect: 'manual'") && e.includes("opaqueredirect"), 'presmerovanie sa zastaví pred follow hopom a hlási sa');
  assert.ok(!/fetch\('http:/.test(e));
}

// --- integračná atrapa stránky (CDP odpoveď z handlera, bez siete) ---
function world(handler, extra = {}) {
  const w = {t: 1000, sent: [], calls: [], plan: {at: 1000, wanted: {tipsport: []}, hot: {tipsport: []}}, verify: {}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); },
    plan: () => w.plan, verify: () => w.verify, say: () => {}, cfg: {...extra.cfg},
    bookConfig: {effective_ceiling_rps: 1, initial_rps: 1, workers: 1},
    load: () => extra.state || {}, save: o => { w.saved = o; },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const b = /body: ("(?:[^"\\]|\\.)*")/.exec(expr);
      const reqBody = b ? JSON.parse(JSON.parse(b[1])) : null;
      w.calls.push({path, body: reqBody, t: w.t});
      w.t += 0.12;
      const r = await handler(path, reqBody, w);
      return typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)};
    }, ...extra.d};
  return w;
}
const verifyRow = (over = {}) => ({request_id: 'v1', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001'], deadline_at: 1004, force_fresh: true, ...over});

// --- prijatá snímka brány pred úspechom: odmietnutá snímka = žiadny úspech ---
{
  const w = world(path => /\/matches\/101/.test(path) ? good : 404);
  const replies = [];
  w.d.uploadVerified = async () => false;
  w.d.verifyResult = async (rid, ok, err) => { replies.push([rid, ok, err]); return true; };
  const c = new TipsportCollector(w.d);
  w.verify = {by_site: {tipsport: [verifyRow()]}};
  await c.step();
  assert.deepEqual(replies, [['v1', false, 'upload_rejected']], 'zhodný výber, ale odmietnutá snímka = neúspech, nie úspech');
  assert.equal(c.verifyReg.stats.confirmed, 0);
}

// --- prijatá snímka pred úspechom: prijatá snímka = úspech ---
{
  const w = world(path => /\/matches\/101/.test(path) ? good : 404);
  const replies = [];
  w.d.uploadVerified = async () => true;
  w.d.verifyResult = async (rid, ok, err) => { replies.push([rid, ok, err]); return true; };
  const c = new TipsportCollector(w.d);
  w.verify = {by_site: {tipsport: [verifyRow()]}};
  await c.step();
  assert.deepEqual(replies, [['v1', true, undefined]]);
  assert.equal(c.verifyReg.stats.confirmed, 1);
}

// --- lehota sa prehodnotí PO prijatí snímky: neskoré prijatie = deadline_exceeded, nie úspech ---
{
  const w = world(path => /\/matches\/101/.test(path) ? good : 404);
  const replies = [];
  w.d.uploadVerified = async () => { w.t += 5; return true; };              // prijatie trvá 5 s > lehota
  w.d.verifyResult = async (rid, ok, err) => { replies.push([rid, ok, err]); return true; };
  const c = new TipsportCollector(w.d);
  w.verify = {by_site: {tipsport: [verifyRow({deadline_at: 1003})]}};
  await c.step();
  assert.deepEqual(replies, [['v1', false, 'deadline_exceeded']]);
  assert.equal(c.verifyReg.stats.confirmed, 0);
}

// --- 404: záporná odpoveď pre riadok registrovaný pred začiatkom odpovede ---
{
  const w = world(() => 404);
  const replies = [];
  w.d.verifyResult = async (rid, ok, err) => { replies.push([rid, ok, err]); return true; };
  const c = new TipsportCollector(w.d);
  w.verify = {by_site: {tipsport: [verifyRow()]}};
  await c.step();
  assert.deepEqual(replies, [['v1', false, 'fixture_not_found']]);
}

// --- zápas medzitým LIVE: PREMATCH výber sa nepotvrdí, ale zápor príde hneď (nie detail každým krokom do lehoty) ---
{
  const live = {match: {...good.match, inLive: true}};
  const w = world(path => /\/matches\/101/.test(path) ? live : 404);
  const replies = [];
  w.d.verifyResult = async (rid, ok, err) => { replies.push([rid, ok, err]); return true; };
  const c = new TipsportCollector(w.d);
  w.verify = {by_site: {tipsport: [verifyRow()]}};
  await c.step();
  await c.step();
  assert.deepEqual(replies, [['v1', false, 'fixture_not_prematch']]);
  assert.equal(w.calls.filter(x => /\/matches\/101/.test(x.path)).length, 1, 'po zápore už žiadny ďalší verify detail');
}

// --- knownTargets: presné ID len z požadovaného pohľadu ---
{
  const viewData = {offerSuperSports: [{id: {superSportId: 20}, name: 'Hádzaná', tabs: [
    {matchView: 'V1', offerCompetitionAnnuals: [{name: 'Liga', matches: [{id: 101, inLive: false, nameFull: 'A - B', dateClosed: '2026-12-06T18:00:00.000+01:00',
      oppRows: [{oppsTab: [{id: 1001, eventId: 5001, odd: 1.9, bettingEnabled: true}, null, {id: null, eventId: 5009, odd: null, bettingEnabled: true}]}]}]}]},
    {matchView: 'V2', offerCompetitionAnnuals: [{name: 'Liga', matches: [{id: 102, nameFull: 'C - D', dateClosed: '2026-12-06T18:00:00.000+01:00',
      oppRows: [{oppsTab: [{id: 1002, eventId: 5002, odd: 2.0, bettingEnabled: true}]}]}]}]}]}]};
  const w = world(path => path === VIEW_PATH ? viewData : 404);
  const c = new TipsportCollector(w.d);
  const rec = [];
  c.views.recordTargets = (view, at, entries) => rec.push({view, at, entries});
  await c.runView('V1', [20]);
  assert.equal(rec.length, 1);
  assert.equal(rec[0].view, 'V1');
  assert.deepEqual(rec[0].entries, [
    {fixtureId: '101', eventId: 5001, oppId: 1001},
    {fixtureId: '101', eventId: 5009, oppId: null},
  ], 'len bunky požadovaného pohľadu, vrátane trhu bez výberu');
  assert.ok(!rec[0].entries.some(e => e.fixtureId === '102'), 'cudzia záložka sa nezapisuje');
  // Jeden zápas v dvoch záložkách má protichodné ceny. Druhý má jednoznačný cieľ.
  const tabs = viewData.offerSuperSports[0].tabs;
  const second = tabs[1].offerCompetitionAnnuals[0].matches;
  second[0].inLive = false;
  const duplicate = structuredClone(tabs[0].offerCompetitionAnnuals[0].matches[0]);
  duplicate.oppRows[0].oppsTab[0].odd = 2.4;
  second.push(duplicate);
  c.verifyReg.sync([verifyRow(), verifyRow({request_id: 'v2', fixture_id: '102', market_ids: ['5002'],
    selection_ids: ['1002']}), verifyRow({request_id: 'v3', fixture_id: '103'})], w.t);
  const replies = [];
  w.d.uploadVerified = async () => true;
  w.d.verifyResult = async (id, ok) => { replies.push([id, ok]); return true; };
  await c.runView('V1', [20]);
  assert.deepEqual(replies, [['v2', true]], 'neprítomnosť ani konflikt v inej záložke nie sú potvrdením');
}

// --- protirečivý dôkaz (rovnaké oppId, iný trh/kurz) = žiadny verdikt ---
{
  const conflictEvent = body(101, [dTable('t1', [cell(1001, 5001, 1.9)]), dTable('t2', [cell(1001, 5002, 1.9)])]);
  const sc = scanForConfirmation(conflictEvent, 'detail', '101', ['1001'], ['5001']);
  assert.equal(sc.selections.get('1001'), 'ambiguous', 'rovnaké oppId v inom trhu je protirečenie');
  const reg = new VerifyRegistry();
  reg.sync([{request_id: 'c1', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001'], deadline_at: 200}], 100);
  const ev = reg.evaluate(sc, reg.pendingFixtures().get('101'), 110, 105);
  assert.equal(ev.confirmed.length, 0); assert.equal(ev.negative.length, 0);
  const conflictPrice = body(101, [dTable('t1', [cell(1001, 5001, 1.9), cell(1001, 5001, 2.5)])]);
  assert.equal(scanForConfirmation(conflictPrice, 'detail', '101', ['1001'], []).selections.get('1001'), 'ambiguous', 'rovnaké oppId s inou cenou je protirečenie');
}

// --- SRL / odložené / dohrané: žiadny verdikt ---
{
  const srl = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])]); srl.match.nameFull = 'Futbal SRL';
  assert.equal(scanForConfirmation(srl, 'detail', '101', ['1001'], []).found, false, 'SRL nedáva verdikt');
  const post = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])]); post.match.postponed = true;
  assert.equal(scanForConfirmation(post, 'detail', '101', ['9999'], []).authoritativeAbsence, false, 'odložené nie je autorita');
  assert.equal(scanForConfirmation(post, 'detail', '101', ['1001'], []).found, false);
  const ended = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])]); ended.match.ended = true;
  assert.equal(scanForConfirmation(ended, 'detail', '101', ['1001'], []).found, false, 'dohrané nedáva verdikt');
  const live = body(101, [dTable('t1', [cell(1001, 5001, 1.9)])]); live.match.inLive = true;
  assert.equal(scanForConfirmation(live, 'detail', '101', ['1001'], []).found, false, 'neistá fáza nesmie potvrdiť PREMATCH');
  delete live.match.inLive;
  assert.equal(scanForConfirmation(live, 'detail', '101', ['1001'], []).found, false, 'chýbajúca fáza rovnako ako v OddsStore');
}
// list fragment s natívnym príznakom hraného stavu sa nepotvrdzuje
{
  const live = {offerSuperSports: [{id: {superSportId: 20}, name: 'H', tabs: [{matchView: 'V1',
    offerCompetitionAnnuals: [{name: 'L', matches: [{id: 101, nameFull: 'A - B', dateClosed: 'x', inLive: true,
      oppRows: [{oppsTab: [cell(1001, 5001, 1.9)]}]}]}]}]}]};
  assert.equal(scanForConfirmation(live, 'list', '101', ['1001'], []).found, false, 'hraný fragment nepotvrdzuje');
}

// --- poškodený/neznámy cieľ sa nesmie ticho vyfiltrovať a potvrdiť zvyškom ---
{
  assert.equal(parseVerifyRow({request_id: 'm', fixture_id: '101', market_ids: ['5001'], selection_ids: ['abc'], deadline_at: 9}, 100), null);
  assert.equal(parseVerifyRow({request_id: 'm', fixture_id: '101', market_ids: '5001', selection_ids: [], deadline_at: 9}, 100), null);
  assert.equal(parseVerifyRow({request_id: 'm', fixture_id: '101', selection_ids: ['1001'], deadline_at: 9}, 100).marketIds.length, 0, 'chýbajúce pole = prázdne, nie poškodené');
}

// --- GROUP_ALL neprázdny a platný tvar pre autoritu ---
{
  assert.equal(detailCompleteness(body(101, [dTable('t1', [cell(1001, 5001, 1.9)])], {groups: [{groupId: 'GROUP_ALL', tableIds: []}]}).match).reason, 'group_all_missing');
  const badShape = body(101, [{id: 't1', name: 'T', boxes: 'x'}]);
  assert.equal(detailCompleteness(badShape.match).reason, 'bad_shape');
  assert.equal(scanForConfirmation(badShape, 'detail', '101', ['9999'], []).authoritativeAbsence, false);
}

// --- vyriešený riadok sa nesmie vrátiť z oneskoreného pollu ---
{
  const reg = new VerifyRegistry();
  const raw = {request_id: 'z', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001'], deadline_at: 200};
  reg.sync([raw], 100);
  assert.equal(reg.size, 1);
  reg.remove(reg.pendingFixtures().get('101'));
  assert.equal(reg.size, 0);
  reg.sync([raw], 101);                       // oneskorený poll vráti ten istý riadok
  assert.equal(reg.size, 0, 'vyriešený riadok sa nevracia');
}

// --- po odmietnutej snímke žiadny neskorší úspech pre ten istý riadok ---
{
  const w = world(path => /\/matches\/101/.test(path) ? good : 404);
  const replies = [];
  w.d.uploadVerified = async () => false;
  w.d.verifyResult = async (rid, ok, err) => { replies.push([rid, ok, err]); return true; };
  const c = new TipsportCollector(w.d);
  w.verify = {by_site: {tipsport: [verifyRow()]}};
  await c.step();
  await c.step();
  assert.deepEqual(replies, [['v1', false, 'upload_rejected']], 'po odmietnutí už žiadny pokus ani úspech');
}

console.log('tipsport-exact: všetky C4 testy prešli');
