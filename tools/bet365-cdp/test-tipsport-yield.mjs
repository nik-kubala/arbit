// Deterministické regresné testy pre Tipsport yield & throughput opravy (#17):
// 1. provenJunk bez podmienky demand===0 + automatická re-promócia po klasifikácii (measured > 0)
// 2. WINNER_WHOLE_MATCH v3/offer dedup pri čerstvom v2/offer (a fallback pri starom / v3cells > 0)
// 3. pickLane: verify absolútna prednosť; nulový pohľad nikdy nepredbieha detail
// 4. per-endpoint latencyClass ('discovery'/'view'/'detail') v AdaptiveRate + TransportTimer
// 5. pickDetail: cls>=2 a blízke <12h detail-only (lead<=60) bez hladovania; farShare=0.10;
//    cold neverShare strop 0.50; eligible-first & nearer-kickoff poradie v never
// 6. detail HTTP 404 stop-loop (absent + ohraničený notFoundAt, obnova až po v2/offer, nie v3/offer)
// 7. presné .every() smerovanie verify na pohľad (čiastočný pohľad ide rovno na detail)
// Bez siete, bez Chrome a bez systémového času.
import assert from 'node:assert/strict';
import {TipsportCollector, tipsportLatencyClass, TIPSPORT_ORIGIN, LIST_PATH, VIEW_PATH} from './tipsport.mjs';
import {MatchBook, ViewBook, planNext, pickDetail, pickLane} from './tipsport-plan.mjs';
import {wireTransportTiming} from './transport-timing.mjs';

const cell = (id, eventId, odd, enabled = true) => ({id, eventId, odd, bettingEnabled: enabled, label: '1', type: '1'});
const matchRow = (id, cells, extra = {}) => ({
  id: Number(id), nameFull: 'A - B', url: '/kurzy/zapas/x/' + id,
  inLive: false, ended: false, dateClosed: '2026-12-06T18:00:00.000+01:00',
  participantHome: 'A', participantVisiting: 'B', countEventTables: 12,
  competitionId: 100, competitionAnnualId: 200,
  oppRows: cells.length ? [{oppsTab: cells}] : [], ...extra,
});
const listPage = (matches, {view = 'WINNER_WHOLE_MATCH', total = matches.length, nextPage = false, sid = 20} = {}) => ({
  pagination: {page: 1, nextPage, limit: 3000, offset: 0},
  offerSuperSports: [{
    id: {superSportId: sid}, name: 'Hádzaná', matchesTotalCount: total,
    tabs: [{name: 'Zápas', matchView: view, offerCompetitionAnnuals: [{competitionId: 100, id: 200, name: 'Liga', matches}]}],
  }],
});
const detailBody = (id, cells = [{id: 1001, eventId: 5001, odd: 2.0, active: true, oppNumber: '1'}]) => ({
  match: {
    id: Number(id), nameFull: 'A - B', dateClosed: '2026-12-06T18:00:00.000+01:00',
    inLive: false, ended: false, superSportId: 20, competitionId: 100, url: '/kurzy/zapas/x/' + id,
    eventTables: [{id: 't1', name: 'Výsledok', boxes: [{id: 'b1', name: null, cells}]}],
    eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: ['t1']}],
  },
});

function world(handler, extra = {}) {
  const w = {
    t: 5000, calls: [], sent: [], saved: {},
    plan: {at: 5000, wanted: {tipsport: []}, hot: {tipsport: []}, scheduling: {tipsport: {rows: {}, views: {}}}},
    verify: {},
  };
  w.d = {
    now: () => w.t,
    sleep: async ms => { w.t += ms / 1000; },
    upload: async item => { w.sent.push(item); },
    uploadVerified: async () => true,
    verifyResult: async () => true,
    plan: () => w.plan,
    verify: () => w.verify,
    say: () => {},
    cfg: {...(extra.cfg || {})},
    bookConfig: extra.bookConfig ?? {effective_ceiling_rps: 10, initial_rps: 1, workers: 1},
    load: () => w.saved,
    save: patch => Object.assign(w.saved, patch),
    off: () => false,
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const b = /body: ("(?:[^"\\]|\\.)*")/.exec(expr);
      const reqBody = b ? JSON.parse(JSON.parse(b[1])) : null;
      w.calls.push({path, body: reqBody, t: w.t});
      const r = await handler(path, reqBody, w);
      return typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)};
    },
    ...(extra.d || {}),
  };
  return w;
}

// --- 1. provenJunk funguje aj s nenulovým coveredMatches/wanted + automaticky sa znova aktivuje pri measured > 0 ---
{
  const now = 10000;
  const matches = new MatchBook();
  for (let i = 0; i < 20; i++) matches.observe('m' + i, {sportId: 20, start: now + 3600, countTables: 10}, now);
  const views = new ViewBook({slowFactor: 6});
  views.declare('ASIAN_TOTAL_25', [20], now - 500);
  const v = views.finish('ASIAN_TOTAL_25', 'ok', now - 400, {rows: 20, cells: 400, openCells: 400});
  // V produkcii coveredMatches obsahuje stovky wanted/overlap zápasov – nesmie zabiť provenJunk.
  v.coveredMatches = new Set(Array.from({length: 20}, (_, i) => 'm' + i));

  const planZero = {
    at: now,
    wanted: {tipsport: Array.from({length: 20}, (_, i) => 'm' + i)},
    overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {m0: {bookmaker_count: 2, identity_provenance: 'verified_anchor'}}}},
    scheduling: {tipsport: {rows: {m0: [2, 1, 0, now + 100, 1, 0]}, views: {}}},
  };
  // Vek 400 s < 1800 s (pomalá diagnostická kadencia): nulový pohľad sa podrží aj s overlap/wanted pokrytím.
  const held = planNext({now, matches, views, discovery: {complete: true, finishedAt: now - 10}, plan: planZero, cfg: {viewSec: 180}});
  assert.equal(held.viewJobs.length, 0, 'provenJunk musí držať nulový pohľad na pomalej kadencii aj s coveredMatches');

  // Po >= 1800 s sa pohľad znova dostane na diagnostickú sondu.
  const probed = planNext({now: now + 1500, matches, views, discovery: {complete: true, finishedAt: now + 1490},
    plan: {...planZero, at: now + 1500}, cfg: {viewSec: 180}});
  assert.deepEqual(probed.viewJobs.map(j => j.view), ['ASIAN_TOTAL_25'], 'po >=1800 s je povolená diagnostická sonda');

  // Dynamická auto-aktivácia (AG-MARKETS): akonáhle brána nameria v3cells > 0, pohľad sa okamžite vráti na 180 s kadenciu!
  const planClassified = {
    ...planZero,
    scheduling: {tipsport: {rows: {m0: [2, 1, 0, now + 100, 1, 0]}, views: {ASIAN_TOTAL_25: [30, 10, 0]}}},
  };
  const promoted = planNext({now, matches, views, discovery: {complete: true, finishedAt: now - 10}, plan: planClassified, cfg: {viewSec: 180}});
  assert.equal(promoted.viewJobs.length, 1);
  assert.equal(promoted.viewJobs[0].view, 'ASIAN_TOTAL_25');
  assert.ok(promoted.viewJobs[0].measured > 0, 'klasifikovaný pohľad sa okamžite vráti na bežnú kadenciu');

  // Skórovanie: merané pohľady sa vážia spôsobilým/overeným pokrytím, nie surovým wanted.
  views.declare('OTHER_TOTAL', [20], now - 500);
  const v2 = views.finish('OTHER_TOTAL', 'ok', now - 400, {rows: 20, cells: 400, openCells: 400});
  v2.coveredMatches = new Set(['m1', 'm2', 'm3', 'm4', 'm5']); // iba raw wanted (mimo rows/overlap)
  const planCompare = {
    ...planZero,
    scheduling: {tipsport: {
      rows: {m0: [2, 1, 0, now + 100, 1, 0]},
      views: {ASIAN_TOTAL_25: [20, 5, 0], OTHER_TOTAL: [20, 5, 0]},
    }},
  };
  const cmp = planNext({now, matches, views, discovery: {complete: true, finishedAt: now - 10}, plan: planCompare, cfg: {viewSec: 180}});
  assert.equal(cmp.viewJobs[0].view, 'ASIAN_TOTAL_25', 'pri rovnakom measured vyhráva pohľad pokrývajúci overený/spôsobilý zápas, nie raw wanted');
  assert.ok(cmp.viewJobs[0].score > cmp.viewJobs[1].score);
}

// --- 2. WINNER_WHOLE_MATCH v3/offer dedup pri čerstvom v2/offer a v3cells === 0 ---
{
  const now = 10000;
  const views = new ViewBook({});
  views.declare('WINNER_WHOLE_MATCH', [20], now - 500);
  views.finish('WINNER_WHOLE_MATCH', 'ok', now - 400, {rows: 50, cells: 150, openCells: 150});
  const planV2Only = {at: now, scheduling: {tipsport: {rows: {}, views: {WINNER_WHOLE_MATCH: [0, 0, 1100]}}}};

  // Čerstvý úplný discovery (< discoverySec * 2 = 120 s) a v3cells === 0 -> preskočiť redundantný v3/offer.
  const dedup = planNext({now, matches: new MatchBook(), views, discovery: {complete: true, finishedAt: now - 40}, plan: planV2Only, cfg: {discoverySec: 60, viewSec: 180}});
  assert.equal(dedup.viewJobs.length, 0, 'WINNER_WHOLE_MATCH sa neopakuje cez v3/offer pri čerstvom v2/offer a v3cells===0');

  // Zastaraný discovery (>= 120 s) -> fallback povolený.
  const staleDisc = planNext({now, matches: new MatchBook(), views, discovery: {complete: true, finishedAt: now - 130}, plan: planV2Only, cfg: {discoverySec: 60, viewSec: 180}});
  assert.deepEqual(staleDisc.viewJobs.map(j => j.view), ['WINNER_WHOLE_MATCH'], 'pri starom discovery ostáva WINNER_WHOLE_MATCH ako záloha');

  // Skutočný v3 výnos (v3cells > 0) -> nezahadzovať.
  const planWithV3 = {at: now, scheduling: {tipsport: {rows: {}, views: {WINNER_WHOLE_MATCH: [15, 2, 1100]}}}};
  const hasV3 = planNext({now, matches: new MatchBook(), views, discovery: {complete: true, finishedAt: now - 40}, plan: planWithV3, cfg: {discoverySec: 60, viewSec: 180}});
  assert.deepEqual(hasV3.viewJobs.map(j => j.view), ['WINNER_WHOLE_MATCH'], 'ak má WINNER_WHOLE_MATCH v3cells > 0, ostáva aktívny');
}

// --- 3. pickLane: verify pred férovosťou; nulový pohľad nepredbieha detail; prioritný pohľad áno ---
{
  const histVerify = Array.from({length: 12}, () => 'verify');
  assert.equal(pickLane({verify: true, discovery: true, view: true, detail: true}, histVerify, {}), 'verify');
  const zeroView = {view: 'Z', verify: [], unprobed: false, measured: 0};
  const goodView = {view: 'G', verify: [], unprobed: false, measured: 5};
  const newView = {view: 'N', verify: [], unprobed: true, measured: 0};
  const verifyView = {view: 'V', verify: ['101'], unprobed: false, measured: 0};
  assert.equal(pickLane({verify: false, discovery: false, view: zeroView, detail: true}, [], {}), 'detail', 'nulový pohľad nepredbehne detail');
  assert.equal(pickLane({verify: false, discovery: false, view: zeroView, detail: false}, [], {}), 'view', 'bez detailu nulový pohľad zbehne');
  assert.equal(pickLane({verify: false, discovery: false, view: goodView, detail: true}, [], {}), 'view', 'measured>0 pohľad predbehne detail');
  assert.equal(pickLane({verify: false, discovery: false, view: newView, detail: true}, [], {}), 'view', 'unprobed pohľad predbehne detail');
  assert.equal(pickLane({verify: false, discovery: false, view: verifyView, detail: true}, [], {}), 'view', 'verify pohľad predbehne detail');
}

// --- 4. per-endpoint latencyClass ('discovery'/'view'/'detail') + AdaptiveRate + TransportTimer ---
{
  assert.equal(tipsportLatencyClass({url: TIPSPORT_ORIGIN + LIST_PATH, method: 'POST'}), 'discovery');
  assert.equal(tipsportLatencyClass({url: TIPSPORT_ORIGIN + VIEW_PATH, method: 'POST'}), 'view');
  assert.equal(tipsportLatencyClass({url: TIPSPORT_ORIGIN + '/rest/offer/v3/matches/8424987?fromResults=false', method: 'GET'}), 'detail');
  assert.equal(tipsportLatencyClass({url: 'https://tipsport.sk/rest/offer/v3/matches/123', method: 'GET'}), 'detail');
  assert.equal(tipsportLatencyClass({url: TIPSPORT_ORIGIN + '/kurzy', method: 'GET'}), undefined);
  assert.equal(tipsportLatencyClass({url: TIPSPORT_ORIGIN + '/rest/offer/v2/offer', method: 'GET'}), undefined);
  assert.equal(tipsportLatencyClass({url: 'https://example.invalid/rest/offer/v2/offer', method: 'POST'}), undefined);
  assert.equal(tipsportLatencyClass(null), undefined);
  assert.equal(tipsportLatencyClass({url: 'not-a-url'}), undefined);

  // End-to-end cez wireTransportTiming: pomalé discovery (400 ms) + view (350 ms) zmiešané s rýchlym
  // detailom (80 ms) sa naučia nezávislé classBaselines a nespustia falošnú latency brzdu.
  const listeners = new Map();
  const fakeSession = {closed: false, on: (ev, fn) => listeners.set(ev, fn)};
  const emit = (ev, p) => listeners.get(ev)?.(p, null);
  const w = world(() => 404, {
    cfg: {tipsport_rate_window_sec: 60},
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 0.5, workers: 1},
  });
  const col = new TipsportCollector(w.d);
  assert.equal(col.adaptive.latencyClass, tipsportLatencyClass);
  assert.equal(col.adaptive.hard, 10);
  const timer = wireTransportTiming({session: fakeSession, col});
  assert.ok(timer);

  let reqSeq = 0;
  const feedSample = (url, method, latencyMs, kind) => {
    const rid = 'r' + (++reqSeq);
    const ts = w.t;
    emit('Network.requestWillBeSent', {requestId: rid, type: 'Fetch', timestamp: ts, request: {url, method}});
    emit('Network.responseReceived', {
      requestId: rid,
      response: {status: 200, timing: {requestTime: ts + 0.01, sendStart: 0, receiveHeadersEnd: latencyMs}},
    });
    col.adaptive.observe(ts, 'ok', kind, true, 0);
  };

  // Okno 1: nauč oddelené baselines (discovery=400ms, view=350ms, detail=80ms)
  for (let i = 0; i < 20; i++) { w.t += 1; feedSample(TIPSPORT_ORIGIN + LIST_PATH, 'POST', 400, 'discovery'); }
  for (let i = 0; i < 20; i++) { w.t += 1; feedSample(TIPSPORT_ORIGIN + VIEW_PATH, 'POST', 350, 'view'); }
  for (let i = 0; i < 25; i++) { w.t += 1; feedSample(TIPSPORT_ORIGIN + '/rest/offer/v3/matches/101?fromResults=false', 'GET', 80, 'refresh'); }
  assert.equal(col.adaptive.adjustments.filter(a => a.reason === 'latency').length, 0, 'učenie oddelených tried nebrzdí');
  assert.ok(col.adaptive.classBaselines.get('discovery') >= 350);
  assert.ok(col.adaptive.classBaselines.get('view') >= 300);
  assert.ok(col.adaptive.classBaselines.get('detail') <= 100);
  assert.ok(w.saved.adaptive_rate?.classBaselines?.discovery >= 350, 'classBaselines sa perzistujú v stave');

  // Okno 2: miešaný provoz (10× discovery 420ms + 20× detail 85ms) – bez tried by 420ms rozbilo detail 80ms baseline!
  const beforeBrakes = col.adaptive.adjustments.filter(a => a.reason === 'latency').length;
  for (let i = 0; i < 10; i++) { w.t += 2; feedSample(TIPSPORT_ORIGIN + LIST_PATH, 'POST', 420, 'discovery'); }
  for (let i = 0; i < 25; i++) { w.t += 2; feedSample(TIPSPORT_ORIGIN + '/rest/offer/v3/matches/102?fromResults=false', 'GET', 85, 'refresh'); }
  assert.equal(col.adaptive.adjustments.filter(a => a.reason === 'latency').length, beforeBrakes,
    'pomalé discovery v miešanom okne nespustí falošnú latency brzdu');

  // Okno 3: skutočná degradácia detailu (80ms -> 450ms) MUSÍ brzdiť (žiadne oslabenie latency ochrany!).
  for (let i = 0; i < 35; i++) { w.t += 2; feedSample(TIPSPORT_ORIGIN + '/rest/offer/v3/matches/103?fromResults=false', 'GET', 450, 'refresh'); }
  assert.ok(col.adaptive.adjustments.some(a => a.reason === 'latency'),
    'skutočná degradácia triedy detail musí naďalej spustiť latency brzdu');
}

// --- 5. pickDetail: farShare=0.10, cls>=2 a <12h expiring cls===1 nehladujú, cold neverShare strop 0.50, eligible+nearer ordering ---
{
  const now = 5000;
  const col = new TipsportCollector(world(() => 404).d);
  assert.equal(col.cfgPlan.farShare, 0.10, 'predvolený farShare znížený na 0.10');
  const wDefault = planNext({now, matches: new MatchBook(), views: new ViewBook(), discovery: {complete: true, finishedAt: now}});
  assert.equal(wDefault.shares.farShare, 0.10);

  // cls >= 2 (verified overlap) nikdy neprebije never, bg ani far – ani pri prázdnej ani plnej histórii.
  const verifiedJob = {id: 'ver', cls: 2, dd: 0, lead: 200, startIn: 7200, never: false, far: false, tier: 'overlap'};
  const neverJob = {id: 'nev', cls: 0, dd: 0, lead: null, startIn: 1800, never: true, far: false, eligible: true, countTables: 50, tier: 'unmatched'};
  const bgJob = {id: 'bg', cls: 0, dd: 0, lead: null, startIn: 3600, never: false, far: false, eligible: true, tier: 'unmatched'};
  const farJob = {id: 'far', cls: 0, dd: 0, lead: null, startIn: 72 * 3600, never: false, far: true, eligible: true, tier: 'unmatched'};
  const allRepeatHist = Array.from({length: 20}, () => ({never: false, tier: 'overlap', cls: 1, far: false}));
  assert.equal(pickDetail([verifiedJob, neverJob, bgJob, farJob], [], {neverShare: 0.25, bgShare: 0.15, farShare: 0.10}).id, 'ver');
  assert.equal(pickDetail([verifiedJob, neverJob, bgJob, farJob], allRepeatHist, {neverShare: 0.25, bgShare: 0.15, farShare: 0.10}).id, 'ver');

  // Near-term (<12h) expirujúci cls===1 detail-only (lead<=60): nikdy neprebitý bg/far/nespôsobilým/far never
  // ani na prázdnej histórii; pri trvalom prúde spôsobilých never drží urgent >= 75 %.
  const expJob = {id: 'exp', cls: 1, dd: 2, lead: 30, startIn: 3600, never: false, far: false, eligible: true, tier: 'unmatched'};
  const ineligNever = {id: 'in', cls: 0, never: true, far: false, eligible: false, countTables: 80, startIn: 1800, tier: 'unmatched'};
  const farNever = {id: 'fn', cls: 0, never: true, far: true, eligible: true, countTables: 80, startIn: 72 * 3600, tier: 'unmatched'};
  assert.equal(pickDetail([expJob, neverJob, bgJob, farJob], [], {neverShare: 0.25, bgShare: 0.15, farShare: 0.10}).id, 'exp',
    'na prázdnej histórii expirujúci detail-only vyhráva');
  assert.equal(pickDetail([expJob, ineligNever, farNever, bgJob, farJob], allRepeatHist, {neverShare: 0.25, bgShare: 0.15, farShare: 0.10}).id, 'exp',
    'bg, far, nespôsobilý ani vzdialený never neprebijú blízky expirujúci detail-only');
  // 20 krokov s trvalým prúdom spôsobilých never: urgent dostane >= 75 %, nikdy sa nevyhladuje (ani na 80 % never).
  const simHist = [];
  let urgentWins = 0;
  const bigNever = Array.from({length: 40}, (_, i) => ({id: 'n' + i, cls: 0, never: true, far: false, eligible: true, countTables: 40, startIn: 3600, tier: 'unmatched'}));
  for (let k = 0; k < 20; k++) {
    const p = pickDetail([expJob, ...bigNever, bgJob, farJob], simHist, {neverShare: 0.25, bgShare: 0.15, farShare: 0.10});
    if (p.id === 'exp') urgentWins++;
    simHist.push({never: p.never, tier: p.tier, cls: p.cls, far: p.far});
  }
  assert.ok(urgentWins >= 15, `expirujúci <12h detail-only dostane >= 75 % slotov (${urgentWins}/20)`);

  // Regresia (#37): >=12h expirovaný cls===1 (mid18h) alebo manifest gap (mk>0, dd===0) na čele near[0]
  // NESMIE skryť blízky <12h expirujúci detail-only (near1h) a pustiť pred neho bg/far/cold neverShare.
  {
    const mid18h = {id: 'mid18h', cls: 1, dd: 2, lead: -5, startIn: 18 * 3600, never: false, far: false, eligible: true, tier: 'unmatched'};
    const near1h = {id: 'near1h', cls: 1, dd: 2, lead: 20, startIn: 3600, never: false, far: false, eligible: true, tier: 'unmatched'};
    const mkGap = {id: 'mkGap', cls: 1, dd: 0, mk: 5, lead: -Infinity, startIn: 3600, never: true, far: false, eligible: true, tier: 'unmatched'};
    const sh = {neverShare: 0.25, bgShare: 0.15, farShare: 0.10};
    assert.equal(pickDetail([mid18h, near1h, bgJob, farJob], [], sh).id, 'near1h',
      'prázdna história s >=12h cls===1 v čele vyberie near1h, nie bg');
    const fullNeverHist = Array.from({length: 20}, () => ({never: true, tier: 'unmatched', cls: 0, far: false}));
    assert.equal(pickDetail([mkGap, near1h, bgJob, farJob], fullNeverHist, sh).id, 'near1h',
      'plná never história s mk>0 v čele vyberie near1h, nie bg');
    const histMid = [];
    let nearWins = 0, bgWins = 0, farWins = 0;
    for (let k = 0; k < 40; k++) {
      const p = pickDetail([mid18h, near1h, ...bigNever, bgJob, farJob], histMid, sh);
      if (p.id === 'near1h') nearWins++;
      if (p.id === 'bg') bgWins++;
      if (p.id === 'far') farWins++;
      histMid.push({never: p.never, tier: p.tier, cls: p.cls, far: p.far});
    }
    assert.ok(nearWins >= 30, `near1h za mid18h dostane >= 75 % slotov (${nearWins}/40)`);
    assert.equal(bgWins, 0, 'bg nikdy nepredbehne near1h');
    assert.equal(farWins, 0, 'far nikdy nepredbehne near1h');
  }

  // Cold neverShare strop: bez urgent pri 40 unread joboch nesmie presiahnuť 0.50 (v starej verzii 0.80).
  const repNoUrgent = {id: 'rep', cls: 1, dd: 1, lead: 100, startIn: 7200, never: false, far: false, tier: 'unmatched'};
  const hist10 = Array.from({length: 20}, (_, i) => ({never: i < 10, cls: 0, tier: 'unmatched', far: false})); // 50 %
  assert.equal(pickDetail([repNoUrgent, ...bigNever], hist10, {neverShare: 0.25, bgShare: 0.15, farShare: 0.10}).id, 'rep',
    'cold neverShare je stropované na 0.50 (nie 0.80)');

  // Poradie v never: eligible (rowOf prítomný) > bližší horizont štartu > countTables.
  const mb = new MatchBook();
  mb.observe('unmappedSoon', {start: now + 1800, countTables: 90}, now);
  mb.observe('eligFar', {start: now + 72 * 3600, countTables: 80}, now);
  mb.observe('eligMid', {start: now + 6 * 3600, countTables: 50}, now);
  mb.observe('eligSoonSmall', {start: now + 1800, countTables: 4}, now);
  mb.observe('eligSoonBig', {start: now + 2400, countTables: 20}, now);
  const planRows = {
    at: now,
    scheduling: {tipsport: {rows: {
      eligFar: [0, 0, 0, null, 0, 0],
      eligMid: [0, 0, 0, null, 0, 0],
      eligSoonSmall: [0, 0, 0, null, 0, 0],
      eligSoonBig: [0, 0, 0, null, 0, 0],
    }, views: {}}},
  };
  const workOrd = planNext({now, matches: mb, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan: planRows});
  assert.equal(pickDetail(workOrd.detailJobs, [], workOrd.shares).id, 'eligSoonBig',
    'v rovnakom <1h horizonte vyhráva väčší countTables pred malým, ale oba pred unmapped a neskorším horizontom');
  mb.forget('eligSoonBig');
  const workOrd2 = planNext({now, matches: mb, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan: planRows});
  assert.equal(pickDetail(workOrd2.detailJobs, [], workOrd2.shares).id, 'eligSoonSmall',
    'bližší horizont (<1h, 4 tabuľky) predbehne vzdialenejší (<12h, 50 tabuliek) aj nespôsobilý (<1h, 90 tabuliek)');
}

// --- 6. detail HTTP 404 stop-loop: absent + notFoundAt, v3/offer neobnoví, až čerstvý v2/offer ---
{
  let return404 = true;
  const w = world(path => {
    if (path === LIST_PATH) return listPage([matchRow(101, [cell(1001, 5001, 1.9)])]);
    if (path === VIEW_PATH) return listPage([matchRow(101, [cell(1001, 5001, 1.9)])], {view: 'V1'});
    if (path.startsWith('/rest/offer/v3/matches/101')) return return404 ? 404 : detailBody(101);
    if (path.startsWith('/rest/offer/v3/matches/999')) return 404;
    return 404;
  });
  w.plan.wanted.tipsport = ['101', '999']; // 999 = wanted-only ID mimo MatchBook
  const c = new TipsportCollector(w.d);
  c.discovery.complete = true;
  c.discovery.finishedAt = w.t;
  c.matches.observe('101', {sportId: 20, start: w.t + 7200, countTables: 10}, w.t);

  // Krok 1 a 2: každý ID dostane presne jeden 404 a skončí bez opakovania.
  await c.step();
  await c.step();
  const callsAfterFirst = w.calls.filter(x => x.path.startsWith('/rest/offer/v3/matches/')).length;
  assert.equal(callsAfterFirst, 2, '101 aj wanted-only 999 skúsia detail raz');
  assert.equal(c.matches.get('101').absent, true, '404 označí zápas v MatchBook ako absent');
  assert.ok(c.notFoundAt.has('101') && c.notFoundAt.has('999'), '404 zaznamená oba ID v notFoundAt');
  assert.equal(c.ops.detail.codes['HTTP 404'], 2, '404 ostáva viditeľné v telemetrii');
  assert.equal(c.state().telemetry.coverage.not_found_suppressed, 2);

  // Ďalšie kroky (aj po uplynutí backoffu): žiadne opakovanie 404!
  w.t += 40;
  w.plan.at = w.t;
  c.discovery.finishedAt = w.t;
  for (let i = 0; i < 5; i++) await c.step();
  assert.equal(w.calls.filter(x => x.path.startsWith('/rest/offer/v3/matches/')).length, 2,
    'po 404 sa detail neopakuje ani pre katalógový ani pre wanted-only zápas');

  // Čiastkový v3/offer pohľad NESMIE zmazať 404 absenciu.
  await c.runView('V1', [20]);
  assert.equal(c.matches.get('101').absent, true, 'v3/offer nezruší 404 absenciu');
  assert.ok(c.notFoundAt.has('101'));

  // Čerstvý v2/offer discovery opätovne pozoruje 101 -> zruší absent aj notFoundAt a umožní detail (200 OK).
  return404 = false;
  await c.runDiscovery();
  assert.equal(c.matches.get('101').absent, false, 'v2/offer zruší absent');
  assert.ok(!c.notFoundAt.has('101'), 'v2/offer vymaže 101 z notFoundAt');
  assert.ok(c.notFoundAt.has('999'), '999 nebolo vo v2/offer – ostáva potlačené');
  w.t += 20;
  w.plan.at = w.t;
  c.discovery.finishedAt = w.t;
  await c.step();
  assert.equal(w.calls.filter(x => x.path.startsWith('/rest/offer/v3/matches/101')).length, 2,
    'po znovuzjavení vo v2/offer sa detail 101 úspešne stiahne');
  assert.equal(w.calls.filter(x => x.path.startsWith('/rest/offer/v3/matches/999')).length, 1,
    'wanted-only 999 sa naďalej neopakuje');
}

// --- 7. presné .every() smerovanie verify na pohľad (čiastočné opp pokrytie ide rovno na detail) ---
{
  const w = world(path => {
    if (path === VIEW_PATH) return listPage([matchRow(101, [cell(1001, 5001, 1.4), cell(1002, 5001, 1.5)])], {view: 'DC_VIEW'});
    if (path.startsWith('/rest/offer/v3/matches/101')) {
      return detailBody(101, [
        {id: 1001, eventId: 5001, odd: 1.4, active: true, oppNumber: '10'},
        {id: 1002, eventId: 5001, odd: 1.5, active: true, oppNumber: '02'},
        {id: 1003, eventId: 5001, odd: 1.3, active: true, oppNumber: '12'},
      ]);
    }
    return 404;
  });
  const c = new TipsportCollector(w.d);
  c.discovery.complete = true;
  c.discovery.finishedAt = w.t;
  c.views.declare('DC_VIEW', [20], 0);
  // Pohľad pozná eventId 5001, ale len bunky 1001 a 1002 (chýba 1003 = dc '12').
  c.views.recordTargets('DC_VIEW', w.t - 10, [
    {fixtureId: '101', eventId: '5001', oppId: '1001'},
    {fixtureId: '101', eventId: '5001', oppId: '1002'},
  ]);
  c.matches.observe('101', {sportId: 20, start: w.t + 7200, countTables: 10, detailAt: w.t - 10}, w.t);

  // Požiadavka žiada bunku 1003 (alebo [1001, 1003]) v trhu 5001: .every() zamietne DC_VIEW -> rovno detail!
  w.verify = {by_site: {tipsport: [{
    request_id: 'v-dc-12', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001', '1003'],
    deadline_at: w.t + 30, force_fresh: true,
  }]}};
  await c.step();
  assert.equal(w.calls.length, 1);
  assert.ok(w.calls[0].path.startsWith('/rest/offer/v3/matches/101'),
    'čiastočný pohľad bez všetkých žiadaných oppId nesmie spáliť view fetch – verify ide rovno na detail');

  // Ak pohľad pokrýva VŠETKY žiadané oppId ([1001, 1002]), verify sa presmeruje na pohľad.
  w.t += 5;
  w.plan.at = w.t;
  c.discovery.finishedAt = w.t;
  w.verify = {by_site: {tipsport: [{
    request_id: 'v-dc-both', fixture_id: '101', market_ids: ['5001'], selection_ids: ['1001', '1002'],
    deadline_at: w.t + 30, force_fresh: true,
  }]}};
  await c.step();
  assert.equal(w.calls.at(-1).path, VIEW_PATH, 'pohľad pokrývajúci všetky žiadané oppId sa použije pre verify');
}

console.log('tipsport-yield: všetky regresné testy (#17) prešli');
