// Rozhodnutia reálneho plánovača pri vhodných, expirovaných aj doposiaľ nepreskúmaných trhoch.
import assert from 'node:assert/strict';
import {MatchBook, ViewBook, planNext, pickDetail} from './tipsport-plan.mjs';
import {TipsportCollector} from './tipsport.mjs';
const VERIFIED = {identity_provenance: 'verified_anchor', bookmaker_count: 2, compatible_market_families: 4};

{
  const now = 10000, matches = new MatchBook();
  const fixtures = {};
  for (let i = 0; i < 100; i++) {
    matches.observe(String(i), {start: now + (i === 99 ? 3000 : 3600), countTables: 2, detailAt: now - 5000}, now);
    if (i > 0) fixtures[i] = {bookmaker_count: 2, identity_provenance: 'diagnostic_candidate'};
  }
  const plan = {at: now, overlap: {tipsport: {signal_version: 1, fixtures}}};
  const work = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now},
    budgetRps: 0.65, plan});
  assert.equal(pickDetail(work.detailJobs, [], work.shares).id, '99');
  assert.equal(work.tierOf('99'), 'unmatched', 'diagnostika nedokazuje identitu');
  assert.equal(work.detailBudget.overlap, 99);
  assert.equal(work.detailBudget.overdue, 99);
  assert.equal(work.detailBudget.solo_due, 1);
  const wl = TipsportCollector.prototype.workload.call({matches, lastDetailBudget: work.detailBudget, d: {now: () => now}});
  assert.equal(wl.overdue, 100, 'pôvodný horizont vrátane sólo ostáva merateľný');
  assert.equal(wl.overlap_overdue, 99);
  assert.equal(wl.solo_due, 1);
}

{
  const now = 10000, matches = new MatchBook(), fixtures = {};
  for (let i = 0; i < 100; i++) {
    matches.observe(String(i), {start: now + 3500 + i, detailAt: now - (i < 20 ? 31 : 2000)}, now);
    fixtures[i] = {bookmaker_count: 2, active_arb_candidate: i < 20};
  }
  const plan = {at: now, overlap: {tipsport: {signal_version: 1, fixtures}}};
  const w = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now},
    cfg: {detailCycleSec: 60}, budgetRps: 0.5, plan});
  const b = w.detailBudget, fast = w.detailJobs.filter(j => j.priority === 2).length;
  assert.ok(b.hot_sec > 31 && b.rotation_sec < 2000 && fast > 0);
  assert.ok(20 / b.hot_sec + fast / 60 + (80 - fast) / b.rotation_sec <= b.rps + 0.0005);
  assert.equal(pickDetail(w.detailJobs, [], w.shares).id, '20', 'plná horúca fronta nevyhladuje ďalšie prekryvy');
}

{
  const now = 5000;
  const matches = new MatchBook();
  matches.observe('V1f', {sportId: 20, start: now + 7200, countTables: 4, detailAt: now - 1000}, now);
  matches.observe('U1f', {sportId: 20, start: now + 7200, countTables: 4, detailAt: now - 1000}, now);
  matches.observe('B1f', {sportId: 20, start: now + 7200, countTables: 4, detailAt: now - 1000}, now);
  const plan = {
    at: now,
    overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {V1f: {...VERIFIED}}}},
    scheduling: {tipsport: {rows: {
      V1f: [2, 2, 0, now + 500, 2],        // overený, použiteľné, splatné len detailom
      U1f: [2, 2, 0, now + 100, 2],        // neoverený, použiteľné, expirácia skôr
      B1f: [2, 0, 0, null, 0],             // použiteľné, čerstvé, bez splatných kľúčov
    }, views: {}}},
  };
  const work = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan, cfg: {}});
  const clsOf = id => work.detailJobs.find(j => j.id === id).cls;
  assert.equal(clsOf('V1f'), 3, 'overený s použiteľnými kľúčmi = trieda 3');
  assert.equal(clsOf('U1f'), 1, 'neoverený so splatným kľúčom = trieda 1');
  assert.equal(clsOf('B1f'), 0, 'použiteľný bez splatných kľúčov = pozadie');
  const order = work.detailJobs.map(j => j.id);
  assert.ok(order.indexOf('V1f') < order.indexOf('U1f') && order.indexOf('U1f') < order.indexOf('B1f'),
    'poradie tried: verified+eligible, eligible-near-expiration, potom pozadie: ' + order);

  // verified NIKDY z hintu: diagnostic provenance ani active_arb_candidate netvoria triedu 3
  const planHint = JSON.parse(JSON.stringify(plan));
  planHint.overlap.tipsport.fixtures = {U1f: {identity_provenance: 'diagnostic_high', bookmaker_count: 3, active_arb_candidate: true}};
  const workHint = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan: planHint, cfg: {}});
  assert.equal(workHint.detailJobs.find(j => j.id === 'U1f').cls, 1, 'hint netvorí verified triedu');

  // stale signál ani starý plán: verified triedy ani boost sa nepriraďujú
  const planStale = JSON.parse(JSON.stringify(plan));
  planStale.overlap.tipsport.stale = true;
  const workStale = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan: planStale, cfg: {}});
  assert.equal(workStale.detailJobs.find(j => j.id === 'V1f').cls, 1, 'stale=true degraduje verified na meranú splatnosť');
  const planOld = JSON.parse(JSON.stringify(plan));
  planOld.at = now - 120;          // plán starý 120 s: hot/boost/tier relikvie sa nepoužijú
  const workOld = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan: planOld, cfg: {}});
  assert.equal(workOld.detailJobs.find(j => j.id === 'V1f').cls, 0, 'starý plán neurčuje ani splatnosť');

  // view-covered downweight: všetky splatné kľúče bulk-obnoviteľné → detail takmer mŕtva práca
  const planCov = JSON.parse(JSON.stringify(plan));
  planCov.scheduling.tipsport.rows.V1f = [2, 2, 2, now + 500, 0];   // bk == dk: pohľady držia čerstvé
  planCov.scheduling.tipsport.rows.U1f = [2, 2, 2, now + 100, 0];
  const workCov = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now}, plan: planCov, cfg: {}});
  const cov = workCov.detailJobs.find(j => j.id === 'V1f');
  assert.ok(cov.viewCovered && cov.score < cov.baseScore, 'view-covered detail dostane downweight');

  // rezerva nepreskúmaného deklarovaného pohľadu: aj proti trvalo vysokému meranému výnosu iných
  const vb = new ViewBook({});
  vb.declare('HOTVIEW', [20], 0);
  const hot = vb.get('HOTVIEW');
  hot.completions = 5; hot.refreshAt = now - 400; hot.rows = 1; hot.openCells = 300; hot.lastRowsAt = now;
  vb.declare('NEWVIEW', [20], 0);
  vb.get('NEWVIEW').refreshAt = now - 400;
  const planProbe = {at: now, scheduling: {tipsport: {rows: {}, views: {HOTVIEW: [200, 100, 0]}}}};
  const workProbe = planNext({now, matches: new MatchBook(), views: vb, discovery: {complete: true, finishedAt: now}, plan: planProbe, cfg: {viewSec: 30}});
  assert.equal(workProbe.viewJobs[0].view, 'NEWVIEW', 'ohraničená rezerva: nepreskúmaný deklarovaný ide pred trvalo silný výnos');
  vb.get('NEWVIEW').completions = 1;
  const workAfter = planNext({now, matches: new MatchBook(), views: vb, discovery: {complete: true, finishedAt: now}, plan: planProbe, cfg: {viewSec: 30}});
  assert.equal(workAfter.viewJobs[0].view, 'HOTVIEW', 'po prvej odpovedi rezerva zaniká a rozhoduje meraná hodnota');
}

// Pri zápase o 5 h je štrukturálny detail splatný až po 600 s. Trh s TTL 300 s
// musí dostať šancu skôr, iba ak jeho potvrdenie naozaj vyžaduje detail.
{
  const now = 5000, matches = new MatchBook();
  for (const id of ['detail', 'covered', 'justFetched']) {
    matches.observe(id, {start: now + 5 * 3600, detailAt: now - (id === 'justFetched' ? 8 : 220)}, now);
  }
  const rows = {detail:[1,1,0,now+80,1],covered:[1,1,1,now+80,0],justFetched:[1,1,0,now+80,1]};
  const plan = {at: now, scheduling: {tipsport: {rows, views:{}}}};
  const work = planNext({now,matches,views:new ViewBook(),discovery:{complete:true,finishedAt:now},plan});
  assert.deepEqual(work.detailJobs.map(j=>j.id), ['detail']);
  const background = {id:'unclassified',tier:'unmatched',cls:0,never:false,far:false};
  const history = Array.from({length:20},()=>({tier:'unmatched',cls:1,never:false,far:false}));
  assert.equal(pickDetail([...work.detailJobs,background],history,work.shares).id,'unclassified',
    'pri nulovom overenom prekryve má pozadie stále vlastnú rezervu');
}

// --- 5. bez signálu brány: poradie neutrálne, žiadna fikcia z posledných hodnôt ---
{
  const now = 5000;
  const matches = new MatchBook();
  matches.observe('X', {sportId: 20, start: now + 7200, countTables: 4, detailAt: now - 1000}, now);
  const work = planNext({now, matches, views: new ViewBook({}), discovery: {complete: true, finishedAt: now},
    plan: {at: now, overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {X: {...VERIFIED}}}}}, cfg: {}});
  const j = work.detailJobs.find(x => x.id === 'X');
  assert.equal(j.cls, 0, 'bez scheduling fragmentu žiadne triedy – neutrálne poradie');
  assert.equal(j.ek, null, 'bez signálu je splnenosť neznáma, nie nula');
}

console.log('Tipsport: poradie detailov, rezerva pozadia a výber pohľadov OK.');
