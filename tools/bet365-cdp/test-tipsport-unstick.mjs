// Deterministické regresné testy R20 pre Tipsport:
// 1. Uvoľnenie zastaraného perzistovaného nízkeho stropu/limitu (~0.58-0.67 rps) a rýchly zdravý nábeh
//    nad 0.58 rps k pracovnému stropu (<= 6 rps < 10 rps hard cap)
// 2. Fail-closed ochrana čerstvých chybových pauz/429 limitov cez reštart (nikdy sa neresetujú)
// 3. Okamžitá fail-closed brzda na 429 API_RATE_LIMIT_REACHED, 403, 302 redirect, 5xx a latency spike
// 4. Littleho zákon workerov (1..4) pod jediným AdaptiveRate + neblokujúci bežný upload (C4 verify ostáva await)
// 5. Horizontová a salvage-first priorita detailov: blízke/overené zápasy ostávajú čerstvé (<300 s) bez
//    EDF špirály a bez topenia vzdialeným (>48 h) chvostom či riedkymi v3 pohľadmi.
// Bez siete, bez Chrome a bez systémového času.
import assert from 'node:assert/strict';
import {TipsportCollector, TIPSPORT_ORIGIN, LIST_PATH, VIEW_PATH} from './tipsport.mjs';
import {MatchBook, ViewBook, planNext, pickDetail, pickLane} from './tipsport-plan.mjs';
import {wireTransportTiming} from './transport-timing.mjs';

const VERIFIED = {identity_provenance: 'verified_anchor', bookmaker_count: 2, compatible_market_families: 4};
const FUTURE = '2026-12-20T18:00:00.000+01:00';
const detailOk = id => ({
  match: {
    id: Number(id), nameFull: 'A - B', dateClosed: FUTURE, inLive: false, ended: false,
    superSportId: 20, competitionId: 100, url: '/kurzy/zapas/x/' + id,
    eventTables: [{id: 't1', name: 'Výsledok', boxes: [{id: 'b1', name: null, cells: [
      {id: 1001, eventId: 5001, odd: 2.0, active: true, oppNumber: '1'},
    ]}]}],
    eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: ['t1']}],
  },
});

function makeWorld(handler, extra = {}) {
  const w = {
    t: extra.startAt ?? 1_797_400_000,
    saved: extra.saved ? JSON.parse(JSON.stringify(extra.saved)) : {},
    calls: [], sent: [],
    plan: extra.plan || {at: extra.startAt ?? 1_797_400_000, disabled: [], wanted: {tipsport: []}, hot: {tipsport: []}},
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
      w.calls.push({path, t: w.t});
      const r = await handler(path, w);
      if (typeof r === 'number') return {s: r};
      if (r && typeof r === 'object' && 's' in r) return r;
      return {s: 200, t: JSON.stringify(r)};
    },
    ...(extra.d || {}),
  };
  return w;
}

// --- 1. Stale persisted ~0.58 / 0.661 rps trap unsticks & ramps decisively on healthy 200s ---
{
  const t0 = 1_797_400_000;
  // Presný tvar produkčného tipsport-state.json: 18 h starý 429, no starý kód posunul limitAt pred 7 min!
  const staleProdState = {
    rate_limits: [t0 - 18 * 3600],
    adaptive_rate: {
      current: 0.58,
      ceiling: 0.58,
      backoff: t0 - 18 * 3600 + 60,
      strikes: 0,
      baseline: 120,
      limit: 0.58,
      limitAt: t0 - 420,
      lastChange: t0 - 420,
      adjustments: [
        {at: t0 - 18 * 3600, from: 0.642, to: 0.481, ceiling: 0.5, reason: 'retry_after'},
        {at: t0 - 420, from: 0.55, to: 0.58, ceiling: 0.58, reason: 'freshness_pressure'},
      ],
    },
  };
  const w = makeWorld(() => detailOk(101), {startAt: t0, saved: staleProdState});
  const col = new TipsportCollector(w.d);
  assert.equal(col.hardRps, 10, 'hard cap ostáva 10 rps');
  assert.equal(col.workingCeilingRps, 6, 'pracovný strop bezpečne pod 10 rps (6 rps)');
  assert.equal(col.adaptive.limit, null, '18 h starý 429 limit sa uvoľní aj pri nedávnom +5%/2h limitAt');
  assert.equal(col.adaptive.ceiling, 6, 'zastaraný zrútený strop 0.58 sa obnoví na pracovný strop');
  assert.equal(col.adaptive.windowSec, 120, 'Tipsport používa 120 s okno namiesto 900 s');

  // Simuluj zdravé 200 odpovede pod dopytom (25 min virtuálneho času): musí dorásť k pracovnému stropu 6 rps!
  const start = w.t;
  while (w.t - start < 25 * 60 && col.rate < 6) {
    if (!await col.adaptive.pace(() => false)) { w.t = col.adaptive.backoff + 1; continue; }
    const reqAt = w.t;
    w.t += 0.08;
    col.adaptive.observe(reqAt, 'ok', 'refresh', true);
  }
  assert.ok(col.rate >= 5.5 && col.rate <= 6.0, `zdravý Tipsport musí rásť rázne nad 0.58 k pracovnému stropu (dostal ${col.rate})`);
  assert.equal(col.adaptive.snapshot().hard_max_rps, 10);
  assert.ok(col.rate <= col.hardRps, 'tempo nikdy neprekročí hard cap');

  // Konfigurovateľný initial_rps (2.0) a working_ceiling_rps (5.0): zastarané nízke s.current (0.45) sa dvihne na 2.0
  const w2 = makeWorld(() => detailOk(101), {
    startAt: t0,
    saved: {adaptive_rate: {current: 0.45, ceiling: 0.5, strikes: 0, backoff: 0, lastChange: t0 - 7200}},
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 2.0, working_ceiling_rps: 5.0, workers: 2},
  });
  const col2 = new TipsportCollector(w2.d);
  assert.equal(col2.rate, 2.0, 'zastarané nízke current bez chýb sa po zvýšení initial_rps posunie na 2.0');
  assert.equal(col2.workingCeilingRps, 5.0);
  const s2 = w2.t;
  while (w2.t - s2 < 15 * 60 && col2.rate < 5.0) {
    if (!await col2.adaptive.pace(() => false)) break;
    const reqAt = w2.t;
    w2.t += 0.08;
    col2.adaptive.observe(reqAt, 'ok', 'refresh', true);
  }
  assert.equal(col2.rate, 5.0, 'konfigurovaný working_ceiling_rps=5.0 zastropuje zdravý nábeh');
}

// --- 2. Genuine recent error cooldowns & recent 429 limits NEVER reset on restart (fail-closed) ---
{
  const t0 = 1_797_400_000;
  // 2a. Čerstvá 429 pred 10 min (backoff už vypršal): limit 0.58 MUSÍ prežiť reštart!
  const recent429 = {
    rate_limits: [t0 - 600],
    adaptive_rate: {
      current: 0.48, ceiling: 0.5, backoff: t0 - 540, strikes: 0,
      limit: 0.58, limitAt: t0 - 600, limitSetAt: t0 - 600, lastChange: t0 - 600,
    },
  };
  const wA = makeWorld(() => detailOk(101), {startAt: t0, saved: recent429});
  const colA = new TipsportCollector(wA.d);
  assert.equal(colA.adaptive.limit, 0.58, 'čerstvý 429 limit (<1 h) sa na reštarte NESMIE vymazať');
  assert.equal(colA.rate, 0.48, 'tempo po nedávnej 429 sa na reštarte nezvýši');
  // 10 min zdravých 200: narastie najviac po naučený limit 0.58, neprekročí ho!
  const sA = wA.t;
  while (wA.t - sA < 600) {
    if (!await colA.adaptive.pace(() => false)) break;
    const reqAt = wA.t;
    wA.t += 0.08;
    colA.adaptive.observe(reqAt, 'ok', 'refresh', true);
  }
  assert.ok(colA.rate <= 0.58 + 1e-9, `rast počas ochrany po 429 nesmie prekročiť 0.58 (${colA.rate})`);

  // 2b. Aktívny backoff alebo blockedUntil alebo strikes > 0 -> všetko ostáva nedotknuté (aj so starým limitAt)
  for (const [label, saved] of [
    ['active_backoff', {adaptive_rate: {current: 0.4, ceiling: 0.5, backoff: t0 + 120, strikes: 1, limit: 0.58, limitAt: t0 - 50000}}],
    ['active_blocked', {blockedUntil: t0 + 900, adaptive_rate: {current: 0.4, ceiling: 0.5, backoff: 0, strikes: 0, limit: 0.58, limitAt: t0 - 50000}}],
    ['active_strikes', {adaptive_rate: {current: 0.4, ceiling: 0.5, backoff: 0, strikes: 2, limit: 0.58, limitAt: t0 - 50000}}],
  ]) {
    const wB = makeWorld(() => detailOk(101), {startAt: t0, saved});
    const colB = new TipsportCollector(wB.d);
    assert.equal(colB.adaptive.limit, 0.58, `${label}: limit sa nesmie vymazať`);
    assert.equal(colB.rate, 0.4, `${label}: current sa nesmie dvihnúť`);
    if (label !== 'active_strikes') assert.equal(colB.blocked(), true, `${label}: zdroj musí zostať blokovaný`);
  }
}

// --- 3. Immediate fail-closed backoff on simulated 429 / 403 / 302 / 5xx / latency spike ---
{
  const t0 = 1_797_400_000;
  // 3a. 429 API_RATE_LIMIT_REACHED pri 4.0 rps: okamžitá pauza >=60 s, 0.75× tempo, 0.9× limit
  let reply = {s: 429, http_status: 429, retry: '0', content_type: 'application/json', error_code: 'API_RATE_LIMIT_REACHED'};
  const w = makeWorld(() => reply, {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 4.0, workers: 1},
    d: {networkPaced: true},
  });
  const col = new TipsportCollector(w.d);
  assert.equal(col.rate, 4.0);
  const r429 = await col.runDetail('101');
  assert.equal(r429.outcome, 'rate_limited');
  assert.equal(col.blocked(), true, '429 musí okamžite zastaviť/pozastaviť zdroj');
  assert.ok(col.blockedUntil >= w.t + 60, '429 pauza najmenej 60 s');
  assert.equal(col.rate, 3.0, '429 zníži tempo o 25 % (4.0 -> 3.0)');
  assert.equal(col.adaptive.limit, 3.6, '429 uloží naučený strop 0.9× (3.6)');
  assert.equal(w.saved.adaptive_rate.limitSetAt, w.t, 'limitSetAt sa uloží');

  // 3b. 403 Forbidden -> okamžitý denial + /__surebet_blocked + 0 ďalších požiadaviek
  const w403 = makeWorld(() => ({s: 403, http_status: 403, retry: null, content_type: 'text/html'}), {
    startAt: t0, bookConfig: {effective_ceiling_rps: 10, initial_rps: 4.0, workers: 1}, d: {networkPaced: true},
  });
  const c403 = new TipsportCollector(w403.d);
  assert.equal((await c403.runDetail('101')).outcome, 'denied');
  assert.equal(c403.blocked(), true);
  assert.equal(w403.sent.filter(m => m.url.endsWith('/__surebet_blocked')).length, 1);
  assert.equal((await c403.runDetail('102')).outcome, 'no_request');
  assert.equal(w403.calls.length, 1, 'po 403 nesmie odísť žiadna ďalšia požiadavka');

  // 3c. 302 redirect -> okamžitý denial
  const w302 = makeWorld(() => ({s: 'redirect'}), {
    startAt: t0, bookConfig: {effective_ceiling_rps: 10, initial_rps: 4.0, workers: 1}, d: {networkPaced: true},
  });
  const c302 = new TipsportCollector(w302.d);
  assert.equal((await c302.runDetail('101')).outcome, 'denied');
  assert.equal(c302.blocked(), true);

  // 3d. 3× 503 transient streak -> okamžitá brzda a pauza
  const w503 = makeWorld(() => 503, {
    startAt: t0, bookConfig: {effective_ceiling_rps: 10, initial_rps: 4.0, workers: 1}, d: {networkPaced: true},
  });
  const c503 = new TipsportCollector(w503.d);
  for (let i = 0; i < 3; i++) await c503.runDetail(String(200 + i));
  assert.equal(c503.blocked(), true, '3× 503 musí okamžite brzdiť');
  assert.equal(c503.rate, 3.0);

  // 3e. Same-class detail latency spike (80 ms -> 450 ms) cez TransportTimer -> brzda!
  const listeners = new Map();
  const fakeSession = {closed: false, on: (ev, fn) => listeners.set(ev, fn)};
  const emit = (ev, p) => listeners.get(ev)?.(p, null);
  const wLat = makeWorld(() => detailOk(101), {
    startAt: t0, bookConfig: {effective_ceiling_rps: 10, initial_rps: 4.0, workers: 1},
  });
  const cLat = new TipsportCollector(wLat.d);
  wireTransportTiming({session: fakeSession, col: cLat});
  let seq = 0;
  const feed = ms => {
    const rid = 'r' + (++seq);
    const ts = wLat.t;
    emit('Network.requestWillBeSent', {requestId: rid, type: 'Fetch', timestamp: ts,
      request: {url: TIPSPORT_ORIGIN + '/rest/offer/v3/matches/101?fromResults=false', method: 'GET'}});
    emit('Network.responseReceived', {requestId: rid,
      response: {status: 200, timing: {requestTime: ts + 0.01, sendStart: 0, receiveHeadersEnd: ms}}});
    cLat.adaptive.observe(ts, 'ok', 'refresh', true, 0);
  };
  for (let i = 0; i < 60; i++) { wLat.t += 2; feed(80); }
  const preSpike = cLat.rate;
  for (let i = 0; i < 65 && !cLat.blocked(); i++) { wLat.t += 2; feed(450); }
  assert.equal(cLat.blocked(), true, 'skutočný latency spike v triede detail musí okamžite brzdiť');
  assert.equal(cLat.adaptive.adjustments.at(-1)?.reason, 'latency');
  assert.ok(cLat.rate < preSpike, `latency spike musí znížiť tempo (${preSpike} -> ${cLat.rate})`);

  // 3f. Reálny produkčný jitter (detail baseline ~174 ms, p95 jitter 280-380 ms) NESMIE spustiť falošnú
  // latency brzdu (ako 05:39-06:24Z na proxmox2), no skutočný 600 ms spike brzdiť MUSÍ.
  {
    const l2 = new Map();
    const s2 = {closed: false, on: (ev, fn) => l2.set(ev, fn)};
    const em2 = (ev, p) => l2.get(ev)?.(p, null);
    const wJit = makeWorld(() => detailOk(101), {
      startAt: t0,
      saved: {adaptive_rate: {current: 0.66, ceiling: 6, classBaselines: {detail: 173.7}}},
      bookConfig: {effective_ceiling_rps: 10, initial_rps: 0.5, workers: 1},
    });
    const cJit = new TipsportCollector(wJit.d);
    wireTransportTiming({session: s2, col: cJit});
    let sq = 0;
    const feedJ = ms => {
      const rid = 'j' + (++sq);
      const ts = wJit.t;
      em2('Network.requestWillBeSent', {requestId: rid, type: 'Fetch', timestamp: ts,
        request: {url: TIPSPORT_ORIGIN + '/rest/offer/v3/matches/101?fromResults=false', method: 'GET'}});
      em2('Network.responseReceived', {requestId: rid,
        response: {status: 200, timing: {requestTime: ts + 0.01, sendStart: 0, receiveHeadersEnd: ms}}});
      cJit.adaptive.observe(ts, 'ok', 'refresh', true, 0);
    };
    for (let i = 0; i < 60; i++) { wJit.t += 2; feedJ(i % 10 === 0 ? 380 : 120); }
    assert.equal(cJit.blocked(), false, 'bežný 380 ms proxy jitter pri 174 ms baseline nesmie falošne brzdiť');
    assert.equal(cJit.adaptive.adjustments.filter(a => a.reason === 'latency').length, 0);
    // Skutočné preťaženie (600 ms > max(2.5*174, 174+350)=524 ms) MUSÍ okamžite brzdiť
    for (let i = 0; i < 65 && !cJit.blocked(); i++) { wJit.t += 2; feedJ(600); }
    assert.equal(cJit.blocked(), true, 'skutočný 600 ms overload spike musí brzdiť fail-closed');
    assert.equal(cJit.adaptive.adjustments.at(-1)?.reason, 'latency');
  }

  // 3g. Ak upstream naozaj vynucuje ~0.70 rps strop, 3600 s limitRelaxSec nesmie vyvolať 3×429/hod hard-stop!
  {
    const wCap = makeWorld(() => detailOk(101), {
      startAt: t0,
      bookConfig: {effective_ceiling_rps: 10, initial_rps: 0.5, workers: 1},
      d: {networkPaced: true},
    });
    const cCap = new TipsportCollector(wCap.d);
    const hard429 = {s: 429, http_status: 429, retry: '0', content_type: 'application/json', error_code: 'API_RATE_LIMIT_REACHED'};
    // 3.5 hodiny simulovaného behu oproti tvrdému 0.70 rps upstream stropu
    let deniedCount = 0;
    const endT = t0 + 3.5 * 3600;
    while (wCap.t < endT) {
      if (cCap.blocked()) { wCap.t = cCap.blockedUntil + 1; continue; }
      const dt = 1 / Math.max(0.1, cCap.rate);
      wCap.t += dt;
      if (cCap.rate > 0.70) {
        wCap.d.evalAsync = async () => hard429;
        const r = await cCap.runDetail('101');
        if (r.outcome === 'denied') deniedCount++;
      } else {
        cCap.adaptive.observe(wCap.t - 0.08, 'ok', 'refresh', true);
      }
    }
    assert.equal(deniedCount, 0, 'pri reálnom 0.70 rps upstream strope nesmie 3600 s relax spustiť 3×429/h hard-stop');
    assert.ok(cCap.adaptive.limit !== null && cCap.adaptive.limit <= 0.75, 'naučený limit drží tempo pri reálnom strope');
  }
}

// --- 4. Trap #4: Little's Law worker scaling (1..4), non-blocking upload, live refreshPressure ---
{
  const t0 = 1_797_400_000;
  // 4a. Central workers=1 (bez explicitného cfg.tipsport_workers) škáluje 1 -> 2 -> 4 a klesne po 429
  const w = makeWorld(() => detailOk(101), {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 0.5, workers: 1},
  });
  const col = new TipsportCollector(w.d);
  assert.equal(col.workers, 1);
  assert.equal(col.targetWorkers(), 1, 'pri 0.5 rps stačí 1 worker');
  col.adaptive.current = 2.0;
  assert.equal(col.targetWorkers(), 2, 'pri 2.0 rps × 0.35 s × 2 škáluje na 2 workerov');
  col.adaptive.current = 5.0;
  assert.equal(col.targetWorkers(), 4, 'pri 5.0 rps škáluje na strop 4 workerov');
  col.adaptive.current = 0.5;
  col.recordRtt(0.35);
  assert.equal(col.targetWorkers(), 1, 'po spomalení sa workeri vrátia späť na 1');
  col.adaptive.current = 1.5;
  col.recordRtt(2.0);
  assert.ok(col.targetWorkers() >= 2 && col.targetWorkers() <= 4, 'vyššie RTT škáluje workerov v medziach 1..4');

  // 4b. Explicitné cfg.tipsport_workers=1 sa prísne rešpektuje
  const wExp = makeWorld(() => detailOk(101), {
    startAt: t0, cfg: {tipsport_workers: 1},
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 5.0, workers: 1},
  });
  const colExp = new TipsportCollector(wExp.d);
  assert.equal(colExp.targetWorkers(), 1, 'explicitné tipsport_workers=1 sa neškáluje');

  // 4c. Bežný detail upload neblokuje worker na HTTP flush; C4 uploadVerified ostáva prísne await
  let releaseUpload;
  const uploadHold = new Promise(res => { releaseUpload = res; });
  const wAsync = makeWorld(() => detailOk(101), {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 2.0, workers: 1},
    d: {
      networkPaced: true,
      upload: item => { wAsync.sent.push(item); return uploadHold; },
    },
  });
  const colAsync = new TipsportCollector(wAsync.d);
  const res = await Promise.race([
    colAsync.runDetail('101'),
    new Promise((_, rej) => setTimeout(() => rej(new Error('runDetail blokoval na upload flush')), 200)),
  ]);
  assert.equal(res.outcome, 'ok', 'bežný sweep detail neblokuje na HTTP flushi');
  assert.equal(wAsync.sent.length, 1, 'položka bola synchrónne zaradená do upload fronty');
  releaseUpload();

  // 4d. Live refreshPressure sa nastaví hneď v step() bez 20 s čakania na state()
  const wPres = makeWorld(() => detailOk(101), {
    startAt: t0, bookConfig: {effective_ceiling_rps: 10, initial_rps: 2.0, workers: 1}, d: {networkPaced: true},
  });
  const colPres = new TipsportCollector(wPres.d);
  colPres.discovery.complete = true;
  colPres.discovery.finishedAt = t0;
  colPres.matches.observe('101', {sportId: 20, start: t0 + 3600, countTables: 10}, t0);
  assert.equal(colPres.refreshPressure, undefined);
  await colPres.step();
  assert.equal(colPres.refreshPressure, true, 'step() okamžite aktualizuje refreshPressure pre AdaptiveRate');
}

// --- 5. Horizon-tiered & salvage-first detail scheduling (no EDF spiral, no >48h tail drowning) ---
{
  const now = 100_000;
  const matches = new MatchBook();
  // Overený prekryv (cls=3), zachrániteľný <3h (lead=+25s), už expirovaný <3h (lead=-1000s),
  // už expirovaný 10h (lead=-5000s), už expirovaný 30h (lead=-9000s), vzdialený >48h s dd>0 aj mk>0
  matches.observe('ver', {sportId: 20, start: now + 6 * 3600, countTables: 10, detailAt: now - 250}, now);
  matches.observe('soonSalvage', {sportId: 20, start: now + 1800, countTables: 10, detailAt: now - 275}, now);
  matches.observe('soonExp', {sportId: 20, start: now + 2400, countTables: 10, detailAt: now - 1300}, now);
  matches.observe('mid10hExp', {sportId: 20, start: now + 10 * 3600, countTables: 10, detailAt: now - 5300}, now);
  matches.observe('day30hExp', {sportId: 20, start: now + 30 * 3600, countTables: 10, detailAt: now - 9300}, now);
  matches.observe('far72hExp', {sportId: 20, start: now + 72 * 3600, countTables: 20, detailAt: now - 4000}, now);
  matches.observe('far72hMk', {sportId: 20, start: now + 72 * 3600, countTables: 20}, now);
  matches.observe('nearUnread', {sportId: 20, start: now + 3600, countTables: 8}, now);

  const plan = {
    at: now,
    overlap: {tipsport: {signal_version: 1, stale: false, fixtures: {ver: {...VERIFIED}}}},
    scheduling: {tipsport: {
      rows: {
        ver: [5, 2, 0, now + 50, 2, 0],
        soonSalvage: [5, 2, 0, now + 25, 2, 0],
        soonExp: [5, 2, 0, now - 1000, 2, 0],
        mid10hExp: [5, 2, 0, now - 5000, 2, 0],
        day30hExp: [5, 2, 0, now - 9000, 2, 0],
        far72hExp: [5, 2, 0, now - 3700, 2, 0],
        far72hMk: [0, 0, 0, null, 0, 4],
        nearUnread: [0, 0, 0, null, 0, 0],
      },
      views: {SPARSE_V: [2, 0, 0], GOOD_V: [30, 10, 0]},
    }},
  };
  const views = new ViewBook({});
  for (const vn of ['SPARSE_V', 'GOOD_V']) {
    views.declare(vn, [20], 0);
    views.finish(vn, 'ok', now - 400, {rows: 20, cells: 200, openCells: 200});
  }
  const work = planNext({now, matches, views, discovery: {complete: true, finishedAt: now - 10}, plan, cfg: {viewSec: 180}});
  const ids = work.detailJobs.map(j => j.id);
  assert.equal(ids[0], 'ver', 'overený prekryv (cls=3) vždy prvý');
  assert.ok(ids.indexOf('soonSalvage') < ids.indexOf('soonExp'),
    'zachrániteľný <3h (+25s) pred už expirovaným <3h (-1000s): ' + ids);
  assert.ok(ids.indexOf('soonExp') < ids.indexOf('mid10hExp'),
    '<3h pred 3-12h: ' + ids);
  assert.ok(ids.indexOf('mid10hExp') < ids.indexOf('day30hExp'),
    '3-12h pred 12-48h (žiadne topenie 30h staro-expirovaným): ' + ids);
  assert.ok(ids.indexOf('day30hExp') < ids.indexOf('far72hExp'),
    '12-48h pred >48h far tail: ' + ids);

  // neverPool nesmie pustiť >48h far72hMk pred blízky nearUnread!
  const noVerJobs = work.detailJobs.filter(j => j.id !== 'ver' && j.id !== 'soonSalvage' && j.id !== 'soonExp' && j.id !== 'mid10hExp');
  const fullRepeatHist = Array.from({length: 20}, () => ({never: false, tier: 'unmatched', cls: 1, far: false}));
  assert.equal(pickDetail(noVerJobs, fullRepeatHist, work.shares).id, 'nearUnread',
    '>48h mk>0 nesmie v neverPool predbehnúť blízky (!far) never zápas');

  // Riedky v3 pohľad [2, 0, 0] nepredbehne detail v pickLane; silný [30, 10, 0] áno (s backfillShare 0.50)
  const sparseV = work.viewJobs.find(v => v.view === 'SPARSE_V');
  const goodV = work.viewJobs.find(v => v.view === 'GOOD_V');
  assert.equal(pickLane({verify: false, discovery: false, view: sparseV, detail: true}, [], {}), 'detail',
    'riedky v3 pohľad [2,0,0] nesmie vytláčať detaily');
  assert.equal(pickLane({verify: false, discovery: false, view: goodV, detail: true}, [], {}), 'view',
    'výnosný v3 pohľad [30,10,0] ostáva prioritný');

  // --- 5b. 1500-fixture steady-state simulation: near-kickoff & verified overlaps stay fresh (<300s)! ---
  // Modeluje 1500 detail-only zápasov pri 2.5 detail/s (5× menej než 10 rps cap, realisticky pod 6 rps working cap):
  // 20 verified overlaps + 80 <3h + 200 3-12h + 500 12-48h + 700 >48h.
  const simStart = 200_000;
  let simNow = simStart;
  const simMatches = new MatchBook();
  const simFx = [];
  const addGroup = (prefix, count, startOffset, verified = false) => {
    for (let i = 0; i < count; i++) {
      const id = `${prefix}${i}`;
      const start = simStart + startOffset + i * 30;
      const last = simStart - 100 - (i % 600); // mix čerstvých a už expirovaných
      simMatches.observe(id, {sportId: 20, start, countTables: 12, detailAt: last}, simStart);
      simFx.push({id, prefix, start, detailAt: last, verified});
    }
  };
  addGroup('ver_', 20, 4 * 3600, true);
  addGroup('soon_', 80, 1800, false);
  addGroup('mid_', 200, 5 * 3600, false);
  addGroup('day_', 500, 18 * 3600, false);
  addGroup('far_', 700, 72 * 3600, false);

  const ovFixtures = {};
  for (const f of simFx) if (f.verified) ovFixtures[f.id] = {...VERIFIED};
  const detailHist = [];
  const simRps = 2.5;
  const steps = Math.round(900 * simRps); // 15 min pri 2.5 detail/s
  for (let s = 0; s < steps; s++) {
    simNow += 1 / simRps;
    const rows = {};
    for (const f of simFx) {
      const exp = f.detailAt + 300;
      const isDue = exp <= simNow + 120;
      rows[f.id] = [5, isDue ? 5 : 0, 0, exp, isDue ? 5 : 0, 0];
    }
    const simPlan = {
      at: simNow,
      overlap: {tipsport: {signal_version: 1, stale: false, fixtures: ovFixtures}},
      scheduling: {tipsport: {rows, views: {}}},
    };
    const wk = planNext({now: simNow, matches: simMatches, views: new ViewBook(),
      discovery: {complete: true, finishedAt: simNow}, plan: simPlan, cfg: {}});
    const pick = pickDetail(wk.detailJobs, detailHist, wk.shares);
    if (pick) {
      detailHist.push({never: pick.never, tier: pick.tier, cls: pick.cls, far: pick.far});
      if (detailHist.length > 40) detailHist.shift();
      const rec = simFx.find(x => x.id === pick.id);
      rec.detailAt = simNow;
      simMatches.observe(rec.id, {detailAt: simNow}, simNow);
    }
  }
  const freshPct = prefix => {
    const grp = simFx.filter(f => f.prefix === prefix);
    return grp.filter(f => simNow - f.detailAt <= 300).length / grp.length;
  };
  const verFresh = freshPct('ver_');
  const soonFresh = freshPct('soon_');
  const midFresh = freshPct('mid_');
  assert.equal(verFresh, 1, `100 % verified overlapov musí ostať čerstvých (<300 s), bolo ${(verFresh * 100).toFixed(1)} %`);
  assert.ok(soonFresh >= 0.95, `>=95 % <3h zápasov musí ostať čerstvých (<300 s), bolo ${(soonFresh * 100).toFixed(1)} %`);
  assert.ok(midFresh >= 0.90, `>=90 % 3-12h zápasov musí ostať čerstvých (<300 s), bolo ${(midFresh * 100).toFixed(1)} %`);

  // --- 5c. Aj pri reálnom upstream strope ~0.66 rps (0.58 detail/s) na 1 867 zápasoch ostávajú
  // overené prekryvy (100 %) a blízke <3h zápasy (>=90 %) čerstvé (<300 s) namiesto celokatalógového 18 000 s P95! ---
  const cStart = 300_000;
  let cNow = cStart;
  const cMatches = new MatchBook();
  const cFx = [];
  const addC = (prefix, count, startOffset, verified = false) => {
    for (let i = 0; i < count; i++) {
      const id = `${prefix}${i}`;
      const start = cStart + startOffset + i * 20;
      const last = cStart - 200 - (i % 900);
      cMatches.observe(id, {sportId: 20, start, countTables: 12, detailAt: last}, cStart);
      cFx.push({id, prefix, start, detailAt: last, verified});
    }
  };
  addC('ver_', 20, 4 * 3600, true);
  addC('soon_', 80, 1800, false);
  addC('mid_', 267, 5 * 3600, false);
  addC('day_', 600, 18 * 3600, false);
  addC('far_', 900, 72 * 3600, false); // spolu presne 1 867 zápasov ako na proxmox2
  const cOv = {};
  for (const f of cFx) if (f.verified) cOv[f.id] = {...VERIFIED};
  const cHist = [];
  const lowRps = 0.58;
  for (let s = 0; s < Math.round(900 * lowRps); s++) {
    cNow += 1 / lowRps;
    const rows = {};
    for (const f of cFx) {
      const exp = f.detailAt + 300;
      const isDue = exp <= cNow + 120;
      rows[f.id] = [5, isDue ? 5 : 0, 0, exp, isDue ? 5 : 0, 0];
    }
    const wk = planNext({
      now: cNow, matches: cMatches, views: new ViewBook(),
      discovery: {complete: true, finishedAt: cNow},
      plan: {at: cNow, overlap: {tipsport: {signal_version: 1, stale: false, fixtures: cOv}}, scheduling: {tipsport: {rows, views: {}}}},
      cfg: {},
    });
    const pick = pickDetail(wk.detailJobs, cHist, wk.shares);
    if (pick) {
      cHist.push({never: pick.never, tier: pick.tier, cls: pick.cls, far: pick.far});
      if (cHist.length > 40) cHist.shift();
      const rec = cFx.find(x => x.id === pick.id);
      rec.detailAt = cNow;
      cMatches.observe(rec.id, {detailAt: cNow}, cNow);
    }
  }
  const cFresh = prefix => {
    const grp = cFx.filter(f => f.prefix === prefix);
    return grp.filter(f => cNow - f.detailAt <= 300).length / grp.length;
  };
  assert.equal(cFresh('ver_'), 1, `pri 0.58 detail/s na 1867 zápasoch: 100 % verified čerstvých (${(cFresh('ver_') * 100).toFixed(1)} %)`);
  assert.ok(cFresh('soon_') >= 0.90, `pri 0.58 detail/s na 1867 zápasoch: >=90 % <3h čerstvých (${(cFresh('soon_') * 100).toFixed(1)} %)`);
}

// --- 6. [P1-1] Transient stopped() in multi-worker run() must latch halt and never hang/orphan worker >= 1 ---
{
  const t0 = 1_797_900_000;
  let stopFlag = false;
  let releaseWorker1;
  const worker1Blocked = new Promise(res => { releaseWorker1 = res; });
  let inFlight = 0;
  let startedCalls = 0;
  const w = makeWorld(async path => {
    startedCalls++;
    inFlight++;
    const callNo = startedCalls;
    const id = (path.match(/matches\/(\d+)/) || [])[1] || '101';
    if (callNo === 2) {
      // Worker 1 ostane uprostred step(), kým worker 0 zbadá prechodné stopped() === true
      await worker1Blocked;
    } else {
      await Promise.resolve();
      // Po prvom kroku workera 0 krátko zapni stopped(), aby worker 0 skončil
      if (callNo === 1) stopFlag = true;
    }
    inFlight--;
    return detailOk(id);
  }, {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 0.5, workers: 1},
    saved: {adaptive_rate: {current: 4.0, ceiling: 6.0, strikes: 0, backoff: 0, lastChange: t0 - 60}},
    d: {networkPaced: true},
  });
  w.d.sleep = async ms => { w.t += ms / 1000; await Promise.resolve(); };
  const col = new TipsportCollector(w.d);
  col.discovery.complete = true;
  col.discovery.finishedAt = t0;
  col.recordRtt(0.5); // 4.0 * 0.5 * 2 = 4 workers (worker 0, 1, 2, 3)
  assert.equal(col.targetWorkers(), 4);
  for (const id of ['101', '102', '103', '104']) {
    col.matches.observe(id, {sportId: 20, start: t0 + 3600, countTables: 10}, t0);
  }
  const runPromise = col.run(() => stopFlag);
  // Nechaj workera 0 dobehnúť krok 1, zbadať stopFlag=true a ukončiť sa, zatiaľ čo worker 1 visí v evalAsync
  for (let i = 0; i < 12; i++) await Promise.resolve();
  assert.equal(stopFlag, true);
  // Prechodný výpadok skončil: stopFlag sa vráti na false A targetWorkers klesne na 1 (predtým by worker 1 navždy zamrzol v waitIdle!)
  stopFlag = false;
  col.adaptive.current = 0.5;
  col.rttSec = 0.25;
  assert.equal(col.targetWorkers(), 1);
  releaseWorker1();
  const reason = await Promise.race([
    runPromise,
    new Promise((_, rej) => setTimeout(() => rej(new Error('run() deadlocked after transient stopped()')), 1000)),
  ]);
  assert.equal(reason, 'stopped', 'prechodné stopped() sa musí zablokovať pre všetkých workerov bez deadlocku');
  assert.equal(inFlight, 0, 'všetky rozbehnuté step() dobehli čisto');

  // 6b. Zaparkovaní workeri (idx >= want) sa nesmú falošne budiť, kým want nestúpne, a pri prechodnom stopped() sa čisto ukončia
  let stopFlagB = false;
  let callsB = 0;
  let maxInFlightAfterShrink = 0;
  let inFlightB = 0;
  let shrunk = false;
  const wB = makeWorld(async path => {
    const callNo = ++callsB;
    inFlightB++;
    if (shrunk && callNo > 4 && inFlightB > maxInFlightAfterShrink) maxInFlightAfterShrink = inFlightB;
    const id = (path.match(/matches\/(\d+)/) || [])[1] || '151';
    if (callNo === 2) {
      // Zníž want zo 4 na 2 -> workeri 2 a 3 po dokončení 1. kroku zaparkujú v waitIdle
      colB.adaptive.current = 2.0;
      colB.rttSec = 0.4; // ceil(2.0 * 0.4 * 2) = 2
      shrunk = true;
    }
    await Promise.resolve();
    if (callNo === 8) stopFlagB = true;
    inFlightB--;
    return detailOk(id);
  }, {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 0.5, workers: 1},
    saved: {adaptive_rate: {current: 4.0, ceiling: 6.0, strikes: 0, backoff: 0, lastChange: t0 - 60}},
    d: {networkPaced: true},
  });
  wB.d.sleep = async ms => { wB.t += ms / 1000; await Promise.resolve(); };
  const colB = new TipsportCollector(wB.d);
  colB.discovery.complete = true;
  colB.discovery.finishedAt = t0;
  colB.recordRtt(0.5);
  for (let i = 151; i <= 170; i++) colB.matches.observe(String(i), {sportId: 20, start: t0 + 3600, countTables: 10}, t0);
  // Prechodný pulz stopped(): po prvej detekcii true sa vráti na false, no všetci zaparkovaní workeri musia skončiť
  let sawStop = false;
  const reasonB = await Promise.race([
    colB.run(() => {
      if (stopFlagB && !sawStop) { sawStop = true; stopFlagB = false; return true; }
      return false;
    }),
    new Promise((_, rej) => setTimeout(() => rej(new Error('run() deadlocked with parked workers')), 1000)),
  ]);
  assert.equal(reasonB, 'stopped');
  assert.equal(sawStop, true);
  assert.ok(maxInFlightAfterShrink <= 2, `po znížení want=2 nesmú bežať viac než 2 workeri (bolo ${maxInFlightAfterShrink})`);
}

// --- 7. [P1-2] Multi-worker networkPaced:true permit-aborted {s: 0} / throw on backoff must not poison AdaptiveRate or pageFail ---
{
  const t0 = 1_797_910_000;
  const gates = [];
  const w = makeWorld(() => new Promise((resolve, reject) => { gates.push({resolve, reject}); }), {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 0.5, workers: 1},
    saved: {adaptive_rate: {current: 4.0, ceiling: 6.0, strikes: 0, backoff: 0, lastChange: t0 - 60}},
    d: {networkPaced: true},
  });
  const col = new TipsportCollector(w.d);
  for (const id of ['201', '202', '203', '204']) {
    col.matches.observe(id, {sportId: 20, start: t0 + 3600, countTables: 10}, t0);
  }
  const p1 = col.runDetail('201');
  const p2 = col.runDetail('202');
  const p3 = col.runDetail('203');
  const p4 = col.runDetail('204');
  assert.equal(gates.length, 4, 'všetci 4 workeri odštartovali požiadavku');
  // Worker 1 dostane 429 API_RATE_LIMIT_REACHED -> pauza AdaptiveRate
  w.t += 0.2;
  gates[0].resolve({s: 429, error_code: 'API_RATE_LIMIT_REACHED', retry: '60'});
  const r1 = await p1;
  assert.equal(r1.outcome, 'rate_limited');
  assert.equal(col.adaptive.paused(), true);
  // CDP createBudgetPermit zamietne čakajúcich 3 súrodencov -> Fetch.failRequest ({s:0}) alebo výnimka evalAsync
  w.t += 0.1;
  gates[1].resolve({s: 0, e: 'TypeError'});
  gates[2].resolve({s: 0, e: 'TypeError'});
  gates[3].reject(new Error('CDP aborted during backoff'));
  const [r2, r3, r4] = await Promise.all([p2, p3, p4]);
  assert.equal(r2.outcome, 'no_request');
  assert.equal(r3.outcome, 'no_request');
  assert.equal(r4.outcome, 'no_request');
  assert.equal(col.pageFail, 0, 'permit-aborted {s:0}/throw nesmie zvýšiť pageFail');
  assert.equal(col.stat.timeout, 0, 'permit-aborted throw nesmie zvýšiť stat.timeout');
  assert.equal(col.stat.requests, 1, 'počíta sa len skutočná požiadavka workera 1');
  assert.equal(col.stat.fail, 1, 'počíta sa len 429 workera 1');
  assert.equal(col.stat.lastStatus, 429, 'lastStatus nesmie byť prepísaný 0/-1');
  assert.equal(col.adaptive.transient, 0, 'AdaptiveRate.transient nesmie byť otrávené');
  assert.equal(col.adaptive.streak, 0, 'AdaptiveRate.streak nesmie byť otrávené');
  for (const id of ['202', '203', '204']) {
    assert.equal(col.fails.has(id), false, `súrodenec ${id} nesmie dostať fails`);
    assert.equal(col.matches.get(id).detailBackoffUntil || 0, 0, `súrodenec ${id} nesmie dostať detailBackoffUntil`);
  }
  // Po skončení 60 s pauzy sa zber čisto zotaví
  w.t += 61;
  assert.equal(col.adaptive.paused(), false);
  const pRec = col.runDetail('202');
  gates[4].resolve(detailOk('202'));
  const rRec = await pRec;
  assert.equal(rRec.outcome, 'ok', 'po pauze sa zber zotaví bez vedľajšieho poškodenia');
  assert.equal(col.pageFail, 0);

  // Fail-closed overenie: skutočné {s: 0} BEZ pauzy/zákazu naďalej musí počítať pageFail, transient aj detailBackoffUntil!
  const pReal0 = col.runDetail('203');
  gates[5].resolve({s: 0, e: 'TypeError'});
  const rReal0 = await pReal0;
  assert.equal(rReal0.outcome, 'http_error');
  assert.equal(col.pageFail, 1, 'skutočné {s:0} mimo pauzy musí zvýšiť pageFail');
  assert.equal(col.adaptive.transient, 1, 'skutočné {s:0} mimo pauzy musí ísť do AdaptiveRate.transient');
  assert.equal(col.adaptive.streak, 1);
  assert.ok(col.matches.get('203').detailBackoffUntil > w.t);
}

// --- 8. [P1-4] Concurrent multi-worker 429 API_RATE_LIMIT_REACHED must extend longer Retry-After without double-cutting ---
{
  const t0 = 1_797_920_000;
  const gates = [];
  const w = makeWorld(() => new Promise(resolve => { gates.push(resolve); }), {
    startAt: t0,
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 0.5, workers: 1},
    saved: {adaptive_rate: {current: 4.0, ceiling: 6.0, strikes: 0, backoff: 0, lastChange: t0 - 60}},
    d: {networkPaced: true},
  });
  const col = new TipsportCollector(w.d);
  const p1 = col.runDetail('301');
  const p2 = col.runDetail('302');
  const p3 = col.runDetail('303');
  assert.equal(gates.length, 3);
  // Worker 1 príde s Retry-After: 60
  w.t = t0 + 0.2;
  gates[0]({s: 429, error_code: 'API_RATE_LIMIT_REACHED', retry: '60'});
  await p1;
  assert.equal(col.adaptive.current, 3.0);
  assert.equal(col.adaptive.limit, 3.6);
  assert.equal(col.adaptive.strikes, 1);
  assert.equal(col.adaptive.backoff, t0 + 60.2);
  assert.equal(col.rateLimits.length, 1);
  // Súbežný worker 2 (startedAt <= rateLimits.at(-1), known === true) príde s dlhším Retry-After: 300
  w.t = t0 + 0.4;
  gates[1]({s: 429, error_code: 'API_RATE_LIMIT_REACHED', retry: '300'});
  await p2;
  assert.equal(col.adaptive.backoff, t0 + 300.4, 'dlhší Retry-After zo súbežného workera musí predĺžiť backoff');
  assert.equal(col.adaptive.current, 3.0, 'súbežný 429 nesmie druhýkrát zrezať current');
  assert.equal(col.adaptive.limit, 3.6, 'súbežný 429 nesmie druhýkrát zrezať limit');
  assert.equal(col.adaptive.strikes, 1, 'súbežný 429 nesmie zvýšiť strikes');
  assert.equal(col.rateLimits.length, 1, 'súbežný 429 nesmie zdvojnásobiť počítadlo 3-za-hodinu');
  assert.equal(col.deniedUntil, 0, 'súbežný 429 nesmie spustiť tvrdý zákaz');
  assert.equal(w.saved.adaptive_rate.backoff, t0 + 300.4, 'predĺžený backoff sa musí perzistovať');
  // Tretí súbežný worker s kratším Retry-After: 90 nesmie skrátiť 300 s backoff
  w.t = t0 + 0.5;
  gates[2]({s: 429, error_code: 'API_RATE_LIMIT_REACHED', retry: '90'});
  await p3;
  assert.equal(col.adaptive.backoff, t0 + 300.4, 'kratší súbežný Retry-After nesmie skrátiť dlhší backoff');
  assert.equal(col.adaptive.current, 3.0);
  assert.equal(col.adaptive.limit, 3.6);
  assert.equal(col.rateLimits.length, 1);
}

// --- 9. [P2-1] Lowering working_ceiling_rps clamps persisted ceiling/current on TipsportCollector restart ---
{
  const t0 = 1_797_930_000;
  const w = makeWorld(() => 404, {
    startAt: t0,
    cfg: {tipsport_working_ceiling_rps: 4.0},
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: 0.5, workers: 1},
    saved: {adaptive_rate: {current: 7.5, ceiling: 8.0, strikes: 0, backoff: 0, lastChange: t0 - 60}},
  });
  const col = new TipsportCollector(w.d);
  assert.equal(col.adaptive.workingCeiling, 4.0);
  assert.equal(col.adaptive.ceiling, 4.0, 'znížený working_ceiling_rps oreže perzistovaný ceiling');
  assert.equal(col.adaptive.current, 4.0, 'znížený working_ceiling_rps oreže perzistovaný current');
  assert.equal(col.adaptive.top(), 4.0);
}

console.log('tipsport-unstick: všetky R20 testy unstick, fail-closed a čerstvosti prešli');
