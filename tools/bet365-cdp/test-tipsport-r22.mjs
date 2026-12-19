// Deterministické regresné testy R22 pre Tipsport (Root Causes A, B, C):
// 1. Root Cause A: konzervatívne uvoľňovanie 429 limitu (7200 s / 1.04×) eliminuje hodinové 429 výpadky
//    pri skutočnom upstream strope ~0.68–0.70 req/s pri zachovaní hard_max_rps=10, Retry-After, 429 brzdy a 3×/h STOP.
// 2. Root Cause C1: rozpočtová pracovná množina detailov (`budgetRps`) pri ~0.65 req/s na 1 310 zápasoch
//    zabráni hromadeniu ~755 ďalekých zombie detailov (>12h/>48h): p50 < 150 s, p95 < 260 s (<300 s TTL),
//    exp_cls === 0, expPct < 5 %, 100 % verified/hot/<12h čerstvých a 0 vyhladovaných v3 pohľadov.
// 3. Root Cause C2: automatické škálovanie pracovnej množiny s rastom AdaptiveRate, živý refreshPressure
//    (bez rastu pri nulovom dopyte), žiadny sport allowlist a okamžité C4 verify mimo pracovnej množiny.
// 4. Root Cause C3: ohraničený podiel (<=12 %) vysokovýnosných v3 pohľadov (>=200 buniek) + ohraničená
//    diagnostická re-sonda (<=1 / 60 s) nízkovýnosných junk pohľadov bez hladovania.
// Bez siete, bez Chrome a bez systémového času.
import assert from 'node:assert/strict';
import {TipsportCollector, VIEW_PATH} from './tipsport.mjs';
import {MatchBook, ViewBook, planNext, pickDetail, pickLane} from './tipsport-plan.mjs';

const VERIFIED = {identity_provenance: 'verified_anchor', bookmaker_count: 2, compatible_market_families: 4};
const FUTURE = '2026-12-25T18:00:00.000+01:00';
const detailOk = id => ({
  match: {
    id: Number(id), nameFull: 'A - B', dateClosed: FUTURE, inLive: false, ended: false,
    superSportId: 16, competitionId: 100, url: '/kurzy/zapas/x/' + id,
    eventTables: [{id: 't1', name: 'Výsledok', boxes: [{id: 'b1', name: null, cells: [
      {id: 1001, eventId: 5001, odd: 2.0, active: true, oppNumber: '1'},
    ]}]}],
    eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: ['t1']}],
  },
});

function makeWorld(handler, extra = {}) {
  const w = {
    t: extra.startAt ?? 1_800_000_000,
    saved: extra.saved ? JSON.parse(JSON.stringify(extra.saved)) : {},
    calls: [], sent: [],
    plan: extra.plan || {at: extra.startAt ?? 1_800_000_000, disabled: [], wanted: {tipsport: []}, hot: {tipsport: []}},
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
    bookConfig: extra.bookConfig ?? {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 0.5, workers: 1},
    load: () => w.saved,
    save: patch => Object.assign(w.saved, patch),
    off: () => false,
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const b = /body: ("(?:[^"\\]|\\.)*")/.exec(expr);
      const reqBody = b ? JSON.parse(JSON.parse(b[1])) : null;
      w.calls.push({path, body: reqBody, t: w.t});
      const r = await handler(path, reqBody, w);
      if (typeof r === 'number') return {s: r};
      if (r && typeof r === 'object' && 's' in r) return r;
      return {s: 200, t: JSON.stringify(r)};
    },
    ...(extra.d || {}),
  };
  return w;
}

// --- 1. Root Cause A: conservative limit relax (7200s / 1.04x) eliminates hourly 429 blackouts ---
{
  const t0 = 1_800_000_000;
  const hard429 = {s: 429, http_status: 429, retry: '0', content_type: 'application/json', error_code: 'API_RATE_LIMIT_REACHED'};
  const w = makeWorld(() => hard429, {startAt: t0, d: {networkPaced: true}});
  const col = new TipsportCollector(w.d);
  assert.equal(col.hardRps, 10, 'hard_max_rps ostáva 10');
  assert.equal(col.adaptive.limitRelaxSec, 7200, 'limitRelaxSec=7200 s (nie 3600 s)');
  assert.equal(col.adaptive.limitRelaxFactor, 1.04, 'limitRelaxFactor=1.04 (nie 1.15)');

  // 12 h simulácia proti tvrdému 0.68 req/s upstream 429 stropu
  const end = t0 + 12 * 3600;
  let settled429 = 0, denied = 0, first429At = null, rateSum = 0, rateSamples = 0;
  while (w.t < end) {
    if (col.blocked()) { w.t = col.blockedUntil + 1; continue; }
    w.t += 1 / Math.max(0.1, col.rate);
    if (w.t - t0 > 1800) { rateSum += col.rate; rateSamples++; }
    if (col.rate > 0.68) {
      const r = await col.runDetail('101');
      if (r.outcome === 'rate_limited') {
        if (first429At === null) first429At = w.t;
        else if (w.t - first429At > 600) settled429++;
      } else if (r.outcome === 'denied') {
        denied++;
        break;
      }
    } else {
      col.adaptive.observe(w.t - 0.08, 'ok', 'refresh', true);
    }
  }
  const avgRps = rateSum / Math.max(1, rateSamples);
  assert.equal(denied, 0, 'pri reálnom 0.68 req/s strope nesmie dôjsť k 3×/h ACCESS-STOP');
  assert.ok(settled429 <= 2, `za 12 h najviac 2 sondy namiesto 12 hodinových výpadkov (bolo ${settled429})`);
  assert.ok(avgRps >= 0.60 && avgRps <= 0.675, `ustálené tempo v [0.60, 0.675] req/s (bolo ${avgRps.toFixed(3)})`);

  // Explicitná konfigurácia bookConfig naďalej prepíše predvolené hodnoty
  const wCustom = makeWorld(() => detailOk(101), {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 0.5, limit_relax_sec: 5400, limit_relax_factor: 1.06},
  });
  const colCustom = new TipsportCollector(wCustom.d);
  assert.equal(colCustom.adaptive.limitRelaxSec, 5400);
  assert.equal(colCustom.adaptive.limitRelaxFactor, 1.06);
}

// --- 2. Root Cause C1: 6-hour Proxmox2 replay (1,310 fixtures, 49 views, 0.65 req/s) ---
{
  const TTL = 300;
  const t0 = 1_800_000_000;
  let now = t0;
  const matches = new MatchBook();
  const views = new ViewBook({});
  const fixtures = [];
  let fid = 1;
  const addF = (n, minH, maxH, verifiedCount = 0) => {
    for (let i = 0; i < n; i++) {
      const id = 'f' + (fid++);
      const start = t0 + (minH + (maxH - minH) * (i / Math.max(1, n))) * 3600;
      fixtures.push({id, start, verified: i < verifiedCount, detailAt: null, v2At: t0,
        detailMarkets: 82, detailCls: 18, v2Markets: 2, closed: false});
      matches.observe(id, {sportId: 16, start, countTables: 40, listAt: t0}, t0);
    }
  };
  addF(48, -0.5, -0.01, 0);
  addF(2, 0.2, 0.9, 1);
  addF(19, 1.0, 2.9, 3);
  addF(60, 3.0, 11.9, 6);
  addF(431, 12.0, 47.9, 5);
  addF(750, 48.0, 144.0, 0);

  const vSpecs = [];
  for (let i = 0; i < 9; i++) vSpecs.push({id: 'VC_' + i, kind: 'view_cls', mkts: 250, openCells: 500});
  for (const [i, m] of [692, 400, 300, 250, 200, 200, 150].entries())
    vSpecs.push({id: 'DO_' + i, kind: 'detail_ov', mkts: m, openCells: m * 2});
  const jkSz = [507, 406, 200, 150, 120, 100, 80, 60];
  for (let i = 0; i < 33; i++) {
    const m = jkSz[i] || 15;
    vSpecs.push({id: 'JK_' + i, kind: 'junk', mkts: m, openCells: m * 2});
  }
  for (const vs of vSpecs) views.declare(vs.id, [16], t0);

  const ovFixtures = {};
  for (const f of fixtures) if (f.verified) ovFixtures[f.id] = {...VERIFIED};
  const rps = 0.65, dt = 1 / rps;
  const laneHist = [], detailHist = [];
  let discAt = t0, lastJunkProbeAt = 0, detailCalls = 0;
  const totalSteps = Math.round(6 * 3600 * rps);

  for (let s = 0; s < totalSteps; s++) {
    now += dt;
    for (const f of fixtures) if (!f.closed && f.start <= now) f.closed = true;
    const rows = {};
    const hasDetail = detailCalls > 5;
    for (const f of fixtures) {
      if (f.closed) continue;
      if (f.detailAt !== null) {
        const exp = f.detailAt + TTL;
        const isDue = exp <= now + 120;
        rows[f.id] = [f.detailCls + 2, isDue ? f.detailCls : 0, 0, exp, isDue ? f.detailCls : 0, 0];
      } else {
        rows[f.id] = [2, 0, 0, f.v2At + TTL, 0, 0];
      }
    }
    const schedViews = {};
    for (const vs of vSpecs) {
      const rec = views.get(vs.id);
      if (rec.completions === 0) continue;
      if (vs.kind === 'view_cls' || (vs.kind === 'detail_ov' && hasDetail)) {
        const isDue = now - rec.refreshAt >= 180;
        schedViews[vs.id] = [vs.mkts, isDue ? vs.mkts : 0, 0];
      }
    }
    const plan = {
      at: now,
      overlap: {tipsport: {signal_version: 1, stale: false, fixtures: ovFixtures}},
      scheduling: {tipsport: {rows, views: schedViews}},
    };
    const work = planNext({now, matches, views,
      discovery: {complete: true, finishedAt: discAt, incompletePauseUntil: 0},
      plan, cfg: {discoverySec: 60, viewSec: 180}, budgetRps: rps});
    const viewDue = work.viewJobs[0] || null;
    const detailPick = pickDetail(work.detailJobs, detailHist, work.shares);
    const junkProbeReady = !!(viewDue && viewDue.junkProbeDue && (now - lastJunkProbeAt >= 60));
    const viewPriority = !!(viewDue && (viewDue.verify.length > 0 || viewDue.unprobed || viewDue.v3due > 0
      || viewDue.measured >= 5 || viewDue.highYieldBulk || junkProbeReady));
    const lane = pickLane({verify: false, discovery: work.discoverJob, view: !!viewDue, viewPriority, detail: !!detailPick}, laneHist, {});
    laneHist.push(lane); if (laneHist.length > 40) laneHist.shift();
    if (lane === 'discovery') {
      discAt = now;
      for (const f of fixtures) if (!f.closed) f.v2At = now;
    } else if (lane === 'view' && viewDue) {
      const vs = vSpecs.find(x => x.id === viewDue.view);
      views.begin(vs.id, now);
      views.finish(vs.id, 'ok', now, {rows: vs.mkts, cells: vs.openCells, openCells: vs.openCells});
      if (viewDue.junkProbeDue) lastJunkProbeAt = now;
    } else if (lane === 'detail' && detailPick) {
      detailHist.push({never: detailPick.never, tier: detailPick.tier, cls: detailPick.cls, far: detailPick.far, fifo: !!detailPick.fifo});
      if (detailHist.length > 40) detailHist.shift();
      const fx = fixtures.find(x => x.id === detailPick.id);
      if (fx) { fx.detailAt = now; matches.observe(fx.id, {detailAt: now}, now); }
      detailCalls++;
    }
  }

  const ages = [], detailAges = [];
  let fresh = 0, exp = 0, expCls = 0;
  for (const f of fixtures) {
    if (f.closed) continue;
    for (let k = 0; k < f.v2Markets; k++) { const a = now - f.v2At; ages.push(a); if (a > TTL) { exp++; expCls++; } else fresh++; }
    if (f.detailAt !== null) {
      const a = now - f.detailAt;
      detailAges.push(a);
      for (let k = 0; k < f.detailMarkets; k++) { ages.push(a); if (a > TTL) { exp++; if (k < f.detailCls) expCls++; } else fresh++; }
    }
  }
  for (const vs of vSpecs) {
    const rec = views.get(vs.id);
    if (rec.completions === 0) continue;
    const a = now - rec.refreshAt;
    const openMkts = Math.round(vs.mkts * 0.72);
    const isCls = vs.kind === 'view_cls' || vs.kind === 'detail_ov';
    for (let k = 0; k < openMkts; k++) { ages.push(a); if (a > TTL) { exp++; if (isCls) expCls++; } else fresh++; }
  }
  ages.sort((a, b) => a - b);
  detailAges.sort((a, b) => a - b);
  const pct = (arr, p) => arr[Math.min(arr.length - 1, Math.floor(p * arr.length))];
  const expPct = 100 * exp / ages.length;
  const starvedViews = vSpecs.filter(vs => views.get(vs.id).completions <= 1).length;
  const openVerified = fixtures.filter(f => !f.closed && f.verified);
  const openSoon = fixtures.filter(f => !f.closed && f.start - now > 0 && f.start - now < 6 * 3600);
  const openNear = fixtures.filter(f => !f.closed && f.start - now > 0 && f.start - now < 12 * 3600);
  const nearFreshPct = openNear.filter(f => f.detailAt !== null && now - f.detailAt < 300).length / openNear.length;

  assert.ok(detailAges.length >= 90 && detailAges.length <= 125, `pracovná množina ohraničená rozpočtom (bolo ${detailAges.length})`);
  assert.ok(detailAges.at(-1) < 280, `žiadny detail v pracovnej množine nesmie expirovať (max=${Math.round(detailAges.at(-1))}s)`);
  assert.ok(openVerified.every(f => f.detailAt !== null && now - f.detailAt < 300), '100 % verified overlapov čerstvých');
  assert.ok(openSoon.every(f => f.detailAt !== null && now - f.detailAt < 300), '100 % <6h zápasov čerstvých');
  assert.ok(nearFreshPct >= 0.85, `>=85 % <12h zápasov čerstvých v rámci 0.65 req/s rozpočtu (bolo ${(nearFreshPct * 100).toFixed(1)} %)`);
  assert.equal(expCls, 0, `0 expirovaných klasifikovaných trhov (bolo ${expCls})`);
  assert.ok(expPct < 4.0, `celková expirácia pod 4 % namiesto 75-80 % (bolo ${expPct.toFixed(2)} %)`);
  assert.ok(pct(ages, 0.5) < 120, `mkt_p50 < 120 s (bolo ${Math.round(pct(ages, 0.5))}s)`);
  assert.ok(pct(ages, 0.95) < 260, `mkt_p95 < 260 s (<300 s TTL, bolo ${Math.round(pct(ages, 0.95))}s)`);
  assert.equal(starvedViews, 0, 'žiadny v3 pohľad neostane vyhladovaný na att=1');
  console.log(`R22 6h replay @0.65 rps: detailed=${detailAges.length}, exp=${expPct.toFixed(2)}%, exp_cls=${expCls}, p50=${Math.round(pct(ages, 0.5))}s, p95=${Math.round(pct(ages, 0.95))}s, max=${Math.round(ages.at(-1))}s`);
}

// --- 3. Root Cause C2: auto-scaling with budgetRps, no sport allowlist, live refreshPressure, C4 verify bypass ---
{
  const t0 = 1_800_100_000;
  const matches = new MatchBook();
  const rows = {};
  // 200 mapped + 50 unmapped (mimo rows) zápasov
  for (let i = 0; i < 200; i++) {
    const id = 'm' + i;
    matches.observe(id, {sportId: 16, start: t0 + (1 + i * 0.5) * 3600, countTables: 20}, t0);
    rows[id] = [2, 0, 0, t0 + 250, 0, 0];
  }
  for (let i = 0; i < 50; i++) {
    const id = 'u' + i;
    matches.observe(id, {sportId: 37, start: t0 + (2 + i) * 3600, countTables: 10}, t0); // Snooker (unmapped)
  }
  const plan = {at: t0, scheduling: {tipsport: {rows, views: {}}}};

  // Pri 0.65 req/s: pracovná množina ~130 (<250), odložené zápasy sú viditeľné v detailBudget.deferred
  const low = planNext({now: t0, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: t0}, plan, budgetRps: 0.65});
  assert.ok(low.detailBudget.working_set < 160 && low.detailBudget.deferred > 90,
    'pri 0.65 req/s sa vzdialený chvost a unmapped odložia mimo pracovnej množiny');
  assert.ok(!low.detailJobs.some(j => j.id === 'm199'), 'vzdialený >48h zápas nie je v detailJobs pri 0.65 req/s');

  // Pri 4.0 req/s: pracovná množina sa automaticky rozšíri na všetkých 250 vrátane unmapped športov (žiadny sport allowlist!)
  const high = planNext({now: t0, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: t0}, plan, budgetRps: 4.0});
  assert.equal(high.detailBudget.deferred, 0, 'pri 4.0 req/s sú prijaté všetky zápasy');
  assert.equal(high.detailBudget.working_set, 250);
  assert.ok(high.detailJobs.some(j => j.id === 'u49'), 'unmapped šport dostane detail bez allowlistu, keď je rozpočet');

  // C4 verify na odložený >48h zápas (mimo pracovnej množiny) beží OKAMŽITE v 1. kroku!
  const w = makeWorld(path => {
    const m = path.match(/matches\/(\d+)/);
    return m ? detailOk(m[1]) : 404;
  }, {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 0.5, workers: 1},
    d: {networkPaced: true},
  });
  const col = new TipsportCollector(w.d);
  col.discovery.complete = true;
  col.discovery.finishedAt = t0;
  for (let i = 0; i < 200; i++) {
    col.matches.observe(String(1000 + i), {sportId: 16, start: t0 + (1 + i) * 3600, countTables: 20}, t0);
  }
  // 1199 je >200 h v budúcnosti (mimo pracovnej množiny pri 0.5 req/s), no C4 verify ho musí overiť hneď!
  w.verify = {by_site: {tipsport: [{
    request_id: 'v-far', fixture_id: '1199', market_ids: ['5001'], selection_ids: ['1001'],
    deadline_at: t0 + 20, force_fresh: true,
  }]}};
  await col.step();
  assert.equal(w.calls.length, 1);
  assert.ok(w.calls[0].path.includes('/matches/1199'), 'C4 verify obíde detail working-set cap okamžite');
  assert.equal(col.refreshPressure, true, 'odložené detaily mimo pracovnej množiny držia refreshPressure=true');
  assert.ok(col.state().telemetry.detail_budget && col.state().telemetry.detail_budget.deferred > 0,
    'detail_budget telemetria je publikovaná v state()');

  // Nulový dopyt (všetky zápasy čerstvé a deferred === 0) -> refreshPressure === false
  const wIdle = makeWorld(() => detailOk(101), {
    startAt: t0, bookConfig: {effective_ceiling_rps: 10, initial_rps: 1.0, workers: 1}, d: {networkPaced: true},
  });
  const colIdle = new TipsportCollector(wIdle.d);
  colIdle.discovery.complete = true; colIdle.discovery.finishedAt = t0;
  colIdle.matches.observe('101', {sportId: 16, start: t0 + 7200, countTables: 10, detailAt: t0 - 10}, t0);
  await colIdle.step();
  assert.equal(colIdle.refreshPressure, false, 'bez splatných ani odložených detailov je refreshPressure=false');
}

// Jedna slabá v2 stopa je meraná, ale nestačí na prednosť pred detailom.
// Nesmie zablokovať všetky vysokovýnosné pohľady za ňou.
{
  const t0 = 1_800_200_000;
  const w = makeWorld(path => path === VIEW_PATH
    ? {offerSuperSports: [{id: {superSportId: 16}, tabs: [{matchView: 'GOAL_SCORERS', offerCompetitionAnnuals: []}]}]}
    : detailOk(101), {
    startAt: t0, d: {networkPaced: true},
    plan: {at: t0, scheduling: {tipsport: {rows: {}, views: {WEAK: [0, 0, 1]}}}},
  });
  const col = new TipsportCollector(w.d);
  col.discovery.complete = true; col.discovery.finishedAt = t0;
  col.matches.observe('101', {sportId: 16, start: t0 + 2400, countTables: 20}, t0);
  for (const [view, cells] of [['WEAK', 120], ['GOAL_SCORERS', 11773]]) {
    col.views.declare(view, [16], t0 - 900);
    col.views.finish(view, 'ok', t0 - 684, {rows: 100, cells, openCells: cells});
  }
  await col.step();
  assert.equal(w.calls[0].path, VIEW_PATH);
  assert.equal(w.calls[0].body.matchViewFilters[0].matchView, 'GOAL_SCORERS');
  assert.equal(col.state().telemetry.scheduling.blocked_head_skips, 1);
  w.t += 1; w.plan.at = w.t;
  await col.step();
  assert.equal(w.calls[1].path.split('?')[0], '/rest/offer/v3/matches/101');
}

// --- 4. Root Cause C3: high-yield unclassified views capped <=12% budget; low-yield junk probes rate-limited <=1/60s ---
{
  const t0 = 1_800_200_000;
  const views = new ViewBook({});
  // 40 veľkých neklasifikovaných pohľadov (po 600 buniek) – strop 12 % z 0.65 req/s (= 0.078 req/s) pustí najviac floor(0.078*240)=18!
  for (let i = 0; i < 40; i++) {
    const vn = 'BIG_JUNK_' + String(i).padStart(2, '0');
    views.declare(vn, [16], t0 - 500);
    views.finish(vn, 'ok', t0 - 300, {rows: 300, cells: 600, openCells: 600 + i});
  }
  const plan = {at: t0, scheduling: {tipsport: {rows: {}, views: {}}}};
  const wk = planNext({now: t0, matches: new MatchBook(), views,
    discovery: {complete: true, finishedAt: t0}, plan, cfg: {viewSec: 180}, budgetRps: 0.65});
  const hy = wk.viewJobs.filter(v => v.highYieldBulk);
  assert.ok(hy.length >= 15 && hy.length <= 19, `strop 12 % rozpočtu nepustí záplavu 40 junk pohľadov (pustil ${hy.length})`);
  const hyNames = new Set(hy.map(v => v.view));
  assert.ok(hyNames.has('BIG_JUNK_39') && !hyNames.has('BIG_JUNK_00'),
    'najvyššie openCells dostanú prednosť v rámci 12 % stropu a spodok ostane mimo');

  // Nízkovýnosný junk pohľad po >=1800 s sa v TipsportCollector re-sonduje aj popri splatnom detaile (<= 1 / 60 s)
  const w = makeWorld(path => {
    if (path === VIEW_PATH) return {offerSuperSports: [{id: {superSportId: 16}, name: 'F', tabs: [{matchView: 'TINY_JUNK', offerCompetitionAnnuals: []}]}]};
    return detailOk(101);
  }, {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 1.0, workers: 1},
    plan: {at: t0, wanted: {tipsport: []}, hot: {tipsport: []}, scheduling: {tipsport: {rows: {'101': [2, 2, 0, t0 + 30, 2, 0]}, views: {}}}},
    d: {networkPaced: true},
  });
  const col = new TipsportCollector(w.d);
  col.discovery.complete = true; col.discovery.finishedAt = t0;
  col.matches.observe('101', {sportId: 16, start: t0 + 3600, countTables: 20, detailAt: t0 - 250}, t0);
  col.views.declare('TINY_JUNK', [16], t0 - 3000);
  col.views.finish('TINY_JUNK', 'ok', t0 - 2000, {rows: 10, cells: 20, openCells: 20});
  col.views.declare('TINY_JUNK_2', [16], t0 - 3000);
  col.views.finish('TINY_JUNK_2', 'ok', t0 - 1900, {rows: 10, cells: 20, openCells: 20});
  await col.step();
  assert.equal(w.calls[0].path, VIEW_PATH, 'starý junk pohľad (>=1800 s) dostane diagnostickú sondu aj popri detaile');
  // Ďalší krok hneď o 1 s: druhý junk pohľad čaká 60 s cooldown -> beží detail!
  w.t += 1; w.plan.at = w.t;
  await col.step();
  assert.ok(w.calls[1].path.includes('/matches/101'), '60 s cooldown diagnostických sond chráni detail pred záplavou junk pohľadov');
}

console.log('tipsport-r22: všetky R22 regresné testy (Root Causes A, B, C) prešli');
