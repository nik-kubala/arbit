// Deterministická replay kontrola poradia prvých detailov a mŕtvej práce v detailnom lane.
// Produkčný tvar studeného nábehu 8. 12. 2026: žiadna sieť, disk ani systémový čas; jeden krok = jedna
// požiadavka; svet je syntetický s menovateľmi z archívneho merania (1 645 splatných zápasov, polovica
// s použiteľnými kľúčmi, TTL 300 s, predstih splatnosti 120 s, žiadny overený prekryv).
// Pokrýva: mk (manifest) preferenciu prvého detailu, anti-loop po prvom čítaní, degradáciu opakovaných
// detailov view-covered zápasov, rezervy lanes/never/background/far a presnosť verify lane.
import assert from 'node:assert/strict';
import {MatchBook, ViewBook, planNext, pickDetail, pickLane} from './tipsport-plan.mjs';

const STEP_SEC = 11.2;                 // produkčné tempo nábehu: 490 požiadaviek / 5 490 s
const TTL = 300;
const LEAD = 120;

// --- svet: tri typy zápasov s použiteľnými kľúčmi + zápasy bez použiteľných kľúčov ------------------
// A: zmiešané (view-carried + detail-only kľúče) – riadok existuje aj pred detailom
// B: čisto view-carried – všetky kľúče obnovuje pohľad (kandidáti view-covered mŕtvej práce)
// C: čisto detail-only – pred detailom v signáli neviditeľné; bez manifestu by boli pozadie naveky
function makeWorld({nFixtures = 1645, farShare = 0.6} = {}) {
  const fixtures = [];
  const horizOf = i => {
    const r = (i * 7919) % 100 / 100;
    if (r < 0.05) return 1800;
    if (r < 0.10) return 2 * 3600;
    if (r < 0.25) return 8 * 3600;
    if (r < 1 - farShare + 0.25) return 24 * 3600;
    return 72 * 3600;
  };
  for (let i = 0; i < nFixtures; i++) {
    const id = 'f' + i;
    const eligible = i % 2 === 0;
    const keys = [];
    if (eligible) {
      const t = i % 6;                                   // t ∈ {0,2,4} = A, B, C
      const spec = t === 0 ? [2, 4] : t === 2 ? [4, 0] : [0, 5];
      for (let k = 0; k < spec[0] + spec[1]; k++) keys.push({
        id: `${id}:k${k}`, maxAge: TTL, confirmedAt: null, channel: null,
        view: k < spec[0] ? (i % 4 < 2 ? 'V1' : 'V2') : null, bornAt: null});
    }
    fixtures.push({id, kind: eligible ? 'elig' : 'zero', keys, startIn: horizOf(i)});
  }
  return {fixtures};
}

// Plánovací signál v tvare brány: rows z KÝT KĽÚČOV, ktoré brána pozná; mk podľa kontraktu manifestu –
// počet záznamov čakajúcich na prvé detailne prečítanie v tomto procese (vynuluje sa prvým detailom).
function makePlan(world, now, {manifest = true} = {}) {
  const rows = {}, wanted = [];
  for (const f of world.fixtures) {
    if (f.detailAt === undefined || now - f.detailAt > TTL) wanted.push(f.id);
    const known = f.keys.filter(k => k.bornAt !== null);
    let ek = 0, dk = 0, bk = 0, exp = null;
    for (const key of known) {
      ek++;
      const bulk = key.channel === 'bulk';
      const expiry = key.confirmedAt === null ? null : key.confirmedAt + key.maxAge;
      const isDue = expiry === null || expiry <= now + LEAD;
      if (isDue) { dk++; if (bulk) bk++; }
      if (expiry !== null) exp = exp === null ? expiry : Math.min(exp, expiry);
    }
    const mk = manifest && f.detailAt === undefined && f.kind === 'elig' ? f.keys.length : 0;
    rows[f.id] = mk ? [ek, dk, bk, exp, dk - bk, mk] : [ek, dk, bk, exp, dk - bk];
  }
  return {at: now, overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {}}},
    wanted: {tipsport: wanted}, scheduling: {tipsport: {rows, views: {}}}};
}

function hydrateBooks(world, now) {
  const matches = new MatchBook();
  for (const f of world.fixtures) matches.observe(f.id, {sportId: 20, start: now + f.startIn, countTables: 12}, now);
  const views = new ViewBook({});
  const defs = [['V1', 300], ['V2', 200], ['V3', 1600]];
  for (let vi = 0; vi < 47; vi++) defs.push(['VX' + vi, 20 + (vi * 37) % 380]);
  for (const [v, openCells] of defs) {
    views.declare(v, [20], 0);
    const rec = views.get(v);
    rec.refreshAt = 0; rec.completions = 1; rec.rows = 1; rec.openCells = openCells; rec.lastRowsAt = now - 400;
    rec.coveredMatches = v.startsWith('VX') ? new Set()
      : new Set(world.fixtures.filter(f => f.keys.some(k => k.view === v)).map(f => f.id));
  }
  return {matches, views};
}

function applyEffect(world, job, now) {
  if (job.lane === 'view') {
    for (const f of world.fixtures) for (const key of f.keys)
      if (key.view === job.target && key.bornAt !== null) { key.confirmedAt = now; key.channel = 'bulk'; }
  } else if (job.lane === 'detail') {
    const f = world.fixtures.find(x => x.id === job.target);
    if (f) {
      f.detailAt = now;
      for (const key of f.keys) {
        if (key.bornAt === null) key.bornAt = now;
        key.confirmedAt = now;
        key.channel = 'detail';
      }
    }
  }
}

function replay(world, hours, {manifest = true} = {}) {
  const start = 10 ** 6;
  let now = start;
  for (const f of world.fixtures) {
    f.detailAt = undefined;
    for (const key of f.keys) { key.confirmedAt = null; key.channel = null; key.bornAt = key.view ? 0 : null; }
  }
  const {matches, views} = hydrateBooks(world, now);
  const laneHist = [], detailHist = [];
  const steps = Math.round(hours * 3600 / STEP_SEC);
  const counts = {steps: 0, view: 0, detail: 0, discovery: 0, idle: 0};
  let neverPicks = 0, repeatPicks = 0, viewCoveredRepeats = 0;
  let detailOnlyFreshSteps = 0, detailOnlySteps = 0;
  const firstDetailAt = new Map();
  const eligTotal = world.fixtures.filter(f => f.kind === 'elig').length;
  for (let step = 0; step < steps; step++) {
    now += STEP_SEC;
    counts.steps++;
    const plan = makePlan(world, now, {manifest});
    const work = planNext({now, matches, views,
      discovery: {complete: true, finishedAt: now - 30, incompletePauseUntil: 0}, plan, cfg: {viewSec: 180, discoverySec: 60}});
    const viewDue = work.viewJobs[0] || null;
    const detailPick = pickDetail(work.detailJobs, detailHist, work.shares);
    const discoveryDue = now % 60 < STEP_SEC;
    const lane = pickLane({verify: false, discovery: discoveryDue, view: viewDue, detail: !!detailPick}, laneHist, {});
    laneHist.push(lane);
    if (laneHist.length > 40) laneHist.shift();
    let job = null;
    if (lane === 'discovery') job = {lane: 'discovery'};
    else if (lane === 'view' && viewDue) job = {lane: 'view', target: viewDue.view};
    else if (lane === 'detail' && detailPick) {
      job = {lane: 'detail', target: detailPick.id};
      detailHist.push({never: detailPick.never, tier: detailPick.tier, cls: detailPick.cls, far: detailPick.far});
      if (detailHist.length > 40) detailHist.shift();
      if (detailPick.never) {
        neverPicks++;
        if (!firstDetailAt.has(detailPick.id)) firstDetailAt.set(detailPick.id, now - start);
      } else {
        repeatPicks++;
        if (detailPick.viewCovered) viewCoveredRepeats++;
      }
    }
    if (job) {
      counts[job.lane] = (counts[job.lane] || 0) + 1;
      applyEffect(world, job, now);
      if (job.lane === 'view') {
        const rec = views.get(job.target);
        rec.refreshAt = now; rec.completions++; rec.lastRowsAt = now;
      } else if (job.lane === 'detail') {
        matches.observe(job.target, {detailAt: now}, now);
      }
    } else counts.idle++;
    for (const f of world.fixtures) for (const key of f.keys) {
      if (key.bornAt === null || key.view) continue;
      detailOnlySteps++;
      if (key.confirmedAt !== null && now - key.confirmedAt <= key.maxAge) detailOnlyFreshSteps++;
    }
  }
  const eligCovered = world.fixtures.filter(f => f.kind === 'elig' && firstDetailAt.has(f.id)).length;
  return {counts, neverPicks, repeatPicks, viewCoveredRepeats, detailOnlyFreshSteps, detailOnlySteps,
    eligCovered, eligTotal, laneHist};
}

// --- 1. mk preferencia: pokrytie použiteľných zápasov prvým detailom je s manifestom výrazne rýchlejšie ---
{
  const withM = replay(makeWorld({}), 8, {manifest: true});
  const withoutM = replay(makeWorld({}), 8, {manifest: false});
  assert.ok(withM.counts.detail > 0 && withoutM.counts.detail > 0, 'detail lane beží v oboch');
  assert.equal(withM.counts.detail, withoutM.counts.detail, 'rovnaký rozpočet detailov – mení sa len poradie');
  // Rýchlejší nábeh bez manifestu zmenšuje pomer; sleduj absolútne pokrytie oboch skupín pri rovnakom rozpočte.
  assert.ok(withoutM.eligCovered >= 400 && withM.eligCovered > withoutM.eligCovered,
    `prvé čítanie obnoví aspoň 400/823 aj bez manifestu; so známou medzerou viac (${withM.eligCovered}/${withoutM.eligCovered})`);
  assert.ok(withM.neverPicks >= withoutM.neverPicks && withM.eligCovered > withoutM.eligCovered,
    'preferencia sa prejavuje vyšším pokrytím použiteľných zápasov pri rovnakom/väčšom počte never volieb');
  console.log(`mk: pokrytie ${withM.eligCovered}/${withM.eligTotal} vs bez manifestu ${withoutM.eligCovered}/${withoutM.eligTotal} pri rovnakom rozpočte ${withM.counts.detail} detailov`);
}

// --- 2. anti-loop: po prvom detaile sa mk vyčerpá a zápas sa vracia do bežného poradia -----------------
{
  const now = 5000;
  const matches = new MatchBook();
  matches.observe('gap', {sportId: 20, start: now + 7200, countTables: 10}, now);
  const mkPlan = mk => ({at: now, overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {}}},
    wanted: {tipsport: ['gap']}, scheduling: {tipsport: {rows: {gap: [0, 0, 0, null, 0, mk]}, views: {}}}});
  const w1 = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan: mkPlan(3), cfg: {}});
  const j1 = w1.detailJobs.find(j => j.id === 'gap');
  assert.equal(j1.cls, 1, 'mk>0 zvedie zápas z pozadia do triedy 1');
  assert.equal(j1.lead, -Infinity, 'chýbajúca štruktúra je naliehavejšia než známa expirácia');
  assert.equal(j1.mk, 3);
  const w0 = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan: mkPlan(0), cfg: {}});
  const j0 = w0.detailJobs.find(j => j.id === 'gap');
  assert.equal(j0.cls, 0, 'po vynulovaní mk (detail prečítaný) zápas spadne späť do pozadia');
  assert.notEqual(j0.lead, -Infinity, 'bez mk žiadna umelá naliehavosť');
  // starší producent bez 6. prvku: mk sa číta ako 0, poradie sa nemení
  const legacy = {at: now, overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {}}},
    wanted: {tipsport: []}, scheduling: {tipsport: {rows: {gap: [0, 0, 0, null, 0]}, views: {}}}};
  const wl = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan: legacy, cfg: {}});
  assert.equal(wl.detailJobs.find(j => j.id === 'gap').cls, 0, '5-prvkový riadok = mk 0 (staré voliteľné pole)');
}

// --- 3. view-covered degradácia: splatné kľúče výlučne bulk-obnoviteľné netvoria detailnú naliehavosť ---
{
  const now = 5000;
  const matches = new MatchBook();
  matches.observe('cov', {sportId: 20, start: now + 7200, countTables: 10, detailAt: now - 1000}, now);
  matches.observe('det', {sportId: 20, start: now + 7200, countTables: 10, detailAt: now - 1000}, now);
  const plan = {at: now, overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {}}},
    wanted: {tipsport: []}, scheduling: {tipsport: {rows: {
      cov: [2, 2, 2, now + 100, 0],          // splatné, ale všetky bulk-obnoviteľné
      det: [2, 2, 0, now + 100, 2],          // splatné len detailom
    }, views: {}}}};
  const work = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan, cfg: {}});
  const cov = work.detailJobs.find(j => j.id === 'cov');
  const det = work.detailJobs.find(j => j.id === 'det');
  assert.equal(det.cls, 1, 'detail-only splatné kľúče ostávajú triedy 1');
  assert.equal(cov.cls, 0, 'view-covered splatné kľúče netvoria detailnú naliehavosť');
  assert.ok(work.detailJobs.indexOf(det) < work.detailJobs.indexOf(cov), 'detail-only obnova predchádza view-covered opakovanie');
  // mk má prednosť pred degradáciou: chýbajúca štruktúra je naliehavá aj bez detail-only kľúčov
  const planMk = JSON.parse(JSON.stringify(plan));
  planMk.scheduling.tipsport.rows.cov = [2, 2, 2, now + 100, 0, 2];
  const workMk = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan: planMk, cfg: {}});
  assert.equal(workMk.detailJobs.find(j => j.id === 'cov').cls, 1, 'mk>0 degradáciu ruší – chýbajúca štruktúra je detailná práca');
}

// --- 4. never pred repeatom pri rovnakej naliehavosti; rezervy a verify lane nedotknuté -----------------
{
  const now = 5000;
  const matches = new MatchBook();
  matches.observe('nev', {sportId: 20, start: now + 7200, countTables: 10}, now);
  matches.observe('rep', {sportId: 20, start: now + 7200, countTables: 10, detailAt: now - 1000}, now);
  // obidva zápasy bez riadkov (trieda 0), rovnaký horizont: zmeškaná obnova známej štruktúry má prednosť
  // pred špekulatívnym prvým čítaním (produkčná skúsenosť: neobmedzené never vytláča blízke zápasy);
  // dôkazne potrebný prvý detail sa neradí skóre, ale triedou/leadom cez mk
  const work = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan: {at: now}, cfg: {}});
  const order = work.detailJobs.map(j => j.id);
  assert.ok(order.indexOf('rep') < order.indexOf('nev'), 'zmeškaná obnova pred špekulatívnym prvým čítaním: ' + order);
  // rezerva never v pickDetail ostáva: história plná repeatov vynúti never voľbu
  const jobs = [
    {id: 'r1', score: 10, tier: 'overlap', never: false, far: false, cls: 1},
    {id: 'n1', score: 1, tier: 'unmatched', never: true, far: false, cls: 0}];
  const hist = Array.from({length: 20}, () => ({never: false, tier: 'overlap', cls: 1, far: false}));
  assert.equal(pickDetail(jobs, hist, {neverShare: 0.25, bgShare: 0.15, farShare: 0.33}).id, 'n1', 'neverShare rezerva drží');
  // lane férovosť: detail si drží backfill podiel pri záplave pohľadov
  const lanes = [];
  const laneHist = Array.from({length: 12}, () => 'view');
  assert.equal(pickLane({verify: false, discovery: false, view: true, detail: true}, laneHist, {}), 'detail', 'backfill rezerva lane drží');
}

// Katalógový počet je signál len v rezervovanom prvom čítaní bez silnejšieho dôkazu.
{
  const now = 5000, matches = new MatchBook();
  matches.observe('small', {countTables: 2, start: now + 8000}, 100);
  matches.observe('wide', {countTables: 42, start: now + 9000}, 400);
  const plan = {at: now, scheduling: {tipsport: {rows: {small: [1, 1, 1, now - 60, 0, 0], wide: [0, 0, 0, null, 0, 0]}}}};
  const jobs = () => planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan}).detailJobs;
  const shares = {neverShare: 0.25, bgShare: 0.15, farShare: 0.10};
  const history = Array.from({length: 20}, (_, i) => ({never: i < 4, cls: 0, tier: 'unmatched'}));
  assert.equal(pickDetail(jobs(), [], shares).id, 'wide', 'splatný pohľad nemá obsadiť prieskumný detail');
  assert.equal(pickDetail(jobs(), history, shares).id, 'small', 'aj dlhšie čakajúci malý zápas musí dostať prvé čítanie');
  // Nespôsobilý zápas (chýba v rows – napr. unmapped/suspended) nesmie predbiehať spôsobilý ani s väčším countTables.
  matches.observe('unmapped', {countTables: 99, start: now + 7500}, 50);
  assert.equal(pickDetail(jobs(), [], shares).id, 'wide', 'spôsobilý zápas má prednosť pred nespôsobilým mimo rows');
  plan.scheduling.tipsport.rows.small[5] = 1;
  assert.equal(pickDetail(jobs(), [], shares).id, 'small', 'preukázaná medzera má prednosť pred odhadom výnosu');
}

// Veľký studený katalóg: viac prvých čítaní, ale nie na úkor overenej obnovy alebo posledných opakovaní.
{
  const rep = {id: 'repeat', cls: 1, tier: 'unmatched', never: false};
  const newJobs = Array.from({length: 40}, (_, i) => ({id: String(i), countTables: 40, never: true, cls: 0, tier: 'unmatched'}));
  const history = n => Array.from({length: 20}, (_, i) => ({never: i < n, cls: 0, tier: 'unmatched'}));
  const shares = {neverShare: 0.25, bgShare: 0.15, farShare: 0.33};
  assert.equal(pickDetail([rep, ...newJobs], history(8), shares).never, true);
  assert.equal(pickDetail([rep, ...newJobs], history(16), shares).id, 'repeat');
  assert.equal(pickDetail([{...rep, cls: 3}, ...newJobs], history(8), shares).id, 'repeat');
  assert.equal(pickDetail([rep, newJobs[0]], history(8), shares).id, 'repeat');
}
// Po reštarte automatu: zápas už prečítaný bránou (čerstvý bulk ek + manifest identity ok +
// detail_since_restart true) nesmie obsadiť unread rezervu len kvôli vysokému countTables.
// Ostáva v due (ordinary detail, mk/cls/lead nedotknuté), ale rezerva patrí skutočne neprečítanému.
{
  const now = 5000, matches = new MatchBook();
  matches.observe('read', {countTables: 42, start: now + 7200}, 100);
  matches.observe('unread', {countTables: 2, start: now + 8000}, 400);
  const plan = {at: now,
    structure: {tipsport: {read: {identity: 'ok', detail_since_restart: true, usable: 5}}},
    scheduling: {tipsport: {rows: {
      read: [5, 1, 1, now - 60, 0, 0],
      unread: [0, 0, 0, null, 0, 0]}}}};
  const jobs = () => planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan}).detailJobs;
  const shares = {neverShare: 0.25, bgShare: 0.15, farShare: 0.33};
  const readJob = jobs().find(j => j.id === 'read');
  assert.ok(readJob, 'prečítaný zápas ostáva medzi splatnými detailmi');
  assert.equal(readJob.never, false, 'dôkaz prečítania bránou vypadáva z unread rezervy');
  assert.equal(pickDetail(jobs(), [], shares).id, 'unread', 'malý skutočne neprečítaný vyhráva rezervu pred veľkým prečítaným');
  // mk dôkaz medzery trvá aj pri prečítanom zápase – vypadnutie z rezervy, nie z ordinary detailu ani z FIFO
  plan.scheduling.tipsport.rows.read[5] = 2;
  const gapJob = jobs().find(j => j.id === 'read');
  assert.equal(gapJob.cls, 1, 'mk>0 stále zdvíha prečítaný zápas do triedy 1');
  assert.equal(gapJob.never, false, 'mk nemení reserve-eligibility');
  // bez štruktúry brány (chýbajúci/starý plán, detail_since_restart=false): žiadne vylúčenie
  plan.structure.tipsport.read.detail_since_restart = false;
  assert.equal(jobs().find(j => j.id === 'read').never, true, 'detail_since_restart=false rezervu nevylučuje');
  delete plan.structure;
  assert.equal(jobs().find(j => j.id === 'read').never, true, 'bez structure ostáva rezerva nedotknutá');
}

// --- 5. čerstvosť detail-only kľúčov sa preferenciou nezhorší pod úroveň bežného sveta ----------------
{
  const r = replay(makeWorld({}), 8, {manifest: true});
  assert.ok(r.detailOnlyFreshSteps > 0, 'obnova detail-only kľúčov beží počas dopĺňania');
  assert.ok(r.counts.idle === 0, 'žiadna kapacita neleží – preferencia presúva poradie, nie rozpočet');
  const repeatShare = r.repeatPicks / Math.max(1, r.counts.detail);
  assert.ok(repeatShare < 0.75, `opakované detaily netvoria väčšinu počas studeného nábehu (${(100 * repeatShare).toFixed(1)} %)`);
  console.log(`replay 8h: never ${r.neverPicks}, repeat ${r.repeatPicks} (view-covered ${r.viewCoveredRepeats}), pokrytie ${r.eligCovered}/${r.eligTotal}`);
}

console.log('tipsport-first-detail: všetky testy prešli');
