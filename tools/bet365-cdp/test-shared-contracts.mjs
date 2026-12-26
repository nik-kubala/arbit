// Konformančné testy Wave 0 pre Node/JS zdieľané moduly (C3, C4, C5, C6, C7).
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

import {AdaptiveRate} from './adaptive-rate.mjs';
import {classifyResponseStatus, reportBlocked} from './blocked.mjs';
import {automationSites, CONFIG_SCHEMA, loadBookmakerConfig, toAdaptiveCfg} from './bookmaker-config.mjs';
import {overlapFactor, overlapSnapshot, overlapTier, priorityScore} from './overlap.mjs';
import {createVerifyPoller} from './plan.mjs';
import {createWorkerPool} from './pool.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const VECTORS_PATH = path.resolve(HERE, '../../surebet/ingestion/fixtures/adaptive_rate_vectors.json');

// ------------------------------------------------------------------ C6: AdaptiveRate cross-runtime vectors
{
  const vec = JSON.parse(fs.readFileSync(VECTORS_PATH, 'utf8'));
  for (const c of vec.cases) {
    let now = Number(c.init.start_at);
    const d = {
      now: () => now,
      sleep: async () => {},
      cfg: {
        vec_initial_rps: c.init.initial_rps,
        vec_adaptive_ceiling_rps: c.init.adaptive_ceiling_rps,
        vec_hard_max_rps: c.init.hard_max_rps,
        vec_rate_window_sec: c.init.window_sec,
      },
      load: () => ({}),
      save: () => {},
    };
    const ar = new AdaptiveRate(d, 'vec', c.init.initial_rps, 1, c.init.hard_max_rps);
    for (const s of c.steps || []) {
      now = Number(s.at);
      const started = now - Number(s.latency_ms) / 1000;
      ar.observe(started, s.outcome, s.kind, Boolean(s.demand), Number(s.retry || 0));
    }
    for (const w of c.windows || []) {
      let t = Number(w.start);
      for (let i = 0; i < Number(w.count); i++) {
        now = t;
        const started = now - Number(w.latency_ms) / 1000;
        ar.observe(started, w.outcome, w.kind, Boolean(w.demand), 0);
        t += Number(w.step);
      }
    }
    const exp = c.expect;
    assert.ok(Math.abs(ar.current - exp.current) < 1e-6, `${c.name}: current ${ar.current} != ${exp.current}`);
    if (exp.ceiling !== undefined) assert.ok(Math.abs(ar.ceiling - exp.ceiling) < 1e-6, `${c.name}: ceiling`);
    if (exp.strikes !== undefined) assert.equal(ar.strikes, exp.strikes, `${c.name}: strikes`);
    if (exp.backoff !== undefined) assert.ok(Math.abs(ar.backoff - exp.backoff) < 1e-6, `${c.name}: backoff`);
    if (exp.last_reason !== undefined) {
      assert.ok(ar.adjustments.length > 0 && ar.adjustments.at(-1).reason === exp.last_reason, `${c.name}: reason`);
    }
  }
}

// ------------------------------------------------------------------ C7: bookmaker-config.mjs
{
  const leg = loadBookmakerConfig({configPath: '', legacyCfg: {nike_hard_max_rps: 2.5, nike_initial_rps: 2.0}});
  assert.equal(leg.authoritative_source, 'legacy_fallback');
  assert.equal(leg.bookmakers.nike.effective_ceiling_rps, 2.5);
  assert.equal(leg.bookmakers.nike.freshness_mode, 'legacy');
  assert.equal(leg.bookmakers.nike.authorization_kind, 'operator_attested_unrestricted');

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'sb-cfg-'));
  try {
    const cfgFile = path.join(tmp, 'bookmakers.json');
    fs.writeFileSync(cfgFile, JSON.stringify({
      schema: CONFIG_SCHEMA,
      defaults: {freshness: {prematch_policy_mode: 'unified_300s', candidate_ttl_sec: 300}},
      bookmakers: {
        nike: {enabled: true, desired_max_rps: 20, initial_rps: 6, workers: 6},
        synottip: {enabled: true, mode: 'cdp'},
        stake: {enabled: false, mode: 'cdp'},
        tipos: {enabled: true, mode: 'native'},
        monacobet: {enabled: true, desired_max_rps: 10},
      },
    }));
    const loaded = loadBookmakerConfig({configPath: cfgFile});
    assert.equal(loaded.authoritative_source, 'bookmakers.json');
    assert.equal(loaded.bookmakers.nike.effective_ceiling_rps, 20);
    assert.equal(loaded.bookmakers.nike.initial_rps, 6);
    assert.equal(loaded.bookmakers.nike.workers, 6);
    assert.equal(loaded.bookmakers.nike.freshness_mode, 'unified_300s');
    assert.equal(toAdaptiveCfg(loaded.bookmakers.nike).nike_hard_max_rps, 20);
    assert.equal(toAdaptiveCfg(loaded.bookmakers.nike).nike_adaptive_ceiling_rps, 20);
    assert.deepEqual(automationSites(loaded.bookmakers, ['stake', 'tipos'], true), ['nike', 'synottip']);
    assert.equal(loaded.bookmakers.monacobet.effective_ceiling_rps, 1);
    assert.deepEqual(automationSites(loaded.bookmakers, ['stake', 'synottip', 'monacobet'], false), ['synottip']);
    // Chance (nový zdroj) bez povolenej centrály: ani ručne zadané sites ju nespustia (legacy
    // permits by inak vrátil True napriek denied_403); politika ostatných zdrojov sa nemení.
    assert.deepEqual(automationSites(null, ['nike', 'chance'], true), ['nike']);
    assert.deepEqual(automationSites(null, ['chance'], false), []);
    // Chance je samostatný zdroj: povolenie nezávisí od Tipsportu (legacy AUX väzba odstránená),
    // autorizačné kontroly Chance (enabled + mode cdp) ostávajú.
    assert.deepEqual(automationSites({chance: {enabled: true, mode: 'cdp'}, tipsport: {enabled: false, mode: 'cdp'}}, [], true), ['chance']);
    assert.deepEqual(automationSites({chance: {enabled: false, mode: 'cdp'}, tipsport: {enabled: true, mode: 'cdp'}}, [], true), ['tipsport']);
    assert.deepEqual(automationSites({chance: {enabled: true, mode: 'native'}, tipsport: {enabled: true, mode: 'cdp'}}, [], true), ['tipsport']);

    // Stake: autorizovaný strop 10/s (interný rozpočtový cieľ rovný technickému); efektívny strop
    // pri želaných 10 je min(authorized 10, desired 10, technical 10) = 10. Konzervatívny initial 2 ostáva.
    const stakeFile = path.join(tmp, 'stake.json');
    fs.writeFileSync(stakeFile, JSON.stringify({
      schema: CONFIG_SCHEMA,
      defaults: {freshness: {prematch_policy_mode: 'unified_300s', candidate_ttl_sec: 300}},
      bookmakers: {
        stake: {enabled: true, desired_max_rps: 10, initial_rps: 2},
      },
    }));
    const st = loadBookmakerConfig({configPath: stakeFile}).bookmakers.stake;
    assert.equal(st.operator_desired_max_rps, 10);
    assert.equal(st.effective_ceiling_rps, 10);
    assert.equal(st.initial_rps, 2);
    assert.equal(st.freshness_mode, 'unified_300s');
    assert.equal(st.candidate_ttl_sec, 300);
    assert.equal(st.enabled, true);
    assert.equal(toAdaptiveCfg(st).stake_hard_max_rps, 10);
    // Adaptívny strop štartuje na effektívnom strope (nie initial): učenie smie narásť na obal.
    assert.equal(toAdaptiveCfg(st).stake_adaptive_ceiling_rps, 10);
    // R20: voliteľné adaptive_rate voľby (window_sec, working_ceiling_rps, ramp_*, limit_*) sa mapujú do toAdaptiveCfg.
    const tipFile = path.join(tmp, 'tipsport.json');
    fs.writeFileSync(tipFile, JSON.stringify({
      schema: CONFIG_SCHEMA,
      bookmakers: {
        tipsport: {
          enabled: true, desired_max_rps: 10, initial_rps: 2, workers: 3,
          adaptive_rate: {window_sec: 120, working_ceiling_rps: 6, ramp_factor: 1.25, ramp_add: 0.75, ramp_windows: 1,
            limit_relax_sec: 3600, limit_relax_factor: 1.15, limit_stale_sec: 21600, latency_mult: 2.5, latency_add_ms: 350},
        },
      },
    }));
    const tp = loadBookmakerConfig({configPath: tipFile}).bookmakers.tipsport;
    const tpCfg = toAdaptiveCfg(tp);
    assert.equal(tp.adaptive_window_sec, 120);
    assert.equal(tp.working_ceiling_rps, 0.65);
    assert.equal(tp.initial_rps, 0.65);
    assert.equal(tp.effective_ceiling_rps, 10);
    assert.equal(tpCfg.tipsport_rate_window_sec, 120);
    assert.equal(tpCfg.tipsport_working_ceiling_rps, 0.65);
    assert.equal(tpCfg.tipsport_ramp_factor, 1.25);
    assert.equal(tpCfg.tipsport_ramp_add, 0.75);
    assert.equal(tpCfg.tipsport_ramp_windows, 1);
    assert.equal(tpCfg.tipsport_limit_relax_sec, 3600);
    assert.equal(tpCfg.tipsport_limit_relax_factor, 1.15);
    assert.equal(tpCfg.tipsport_limit_stale_sec, 21600);
    assert.equal(tpCfg.tipsport_latency_mult, 2.5);
    assert.equal(tpCfg.tipsport_latency_add_ms, 350);
    // Legacy fallback režim: žiadne produkčné aktivovanie – tempo ostáva legacy 1 rps
    const stLegacy = loadBookmakerConfig({configPath: '', legacyCfg: {stake_rps: 1}}).bookmakers.stake;
    assert.equal(stLegacy.effective_ceiling_rps, 1);
    assert.equal(stLegacy.operator_desired_max_rps, 1);
    assert.equal(stLegacy.proxy.telemetry_label, 'direct');

    // Fail-closed na inline proxy heslo
    const badFile = path.join(tmp, 'bad.json');
    fs.writeFileSync(badFile, JSON.stringify({
      schema: CONFIG_SCHEMA,
      bookmakers: {nike: {proxy: {mode: 'http', host: 'p', port: 3128, password: 'secret'}}},
    }));
    assert.throws(() => loadBookmakerConfig({configPath: badFile}));
  } finally {
    fs.rmSync(tmp, {recursive: true, force: true});
  }
}

// ------------------------------------------------------------------ C5: pool.mjs
await (async () => {
  let paceCalls = 0;
  let running = 0, peak = 0;
  const pool = createWorkerPool({
    maxWorkers: 3,
    pace: async () => { paceCalls++; return true; },
  });
  const mk = (val, ms = 15) => async () => {
    running++;
    peak = Math.max(peak, running);
    await new Promise(r => setTimeout(r, ms));
    running--;
    return val;
  };
  const a = pool.submit('k1', mk('v1'), {layer: 'detail', priority: 10});
  const aDup = pool.submit('k1', mk('v1-dup'), {layer: 'detail', priority: 10});
  assert.equal(a.deduplicated, false);
  assert.equal(aDup.deduplicated, true);
  const b = pool.submit('k2', mk('v2'), {layer: 'detail', priority: 20});
  const c = pool.submit('k3', mk('v3'), {layer: 'overview', priority: 5});
  const vals = await Promise.all([a.promise, aDup.promise, b.promise, c.promise]);
  assert.deepEqual(vals, ['v1', 'v1', 'v2', 'v3']);
  assert.equal(paceCalls, 3);
  assert.ok(peak <= 3);
  assert.equal(pool.status().deduplicated, 1);
  assert.equal(pool.status().executed, 3);
  pool.stop();
})();

// C5b: pool.mjs – cancel/stop účtovanie bežiacich úloh a chyby s prefixom "deadline"
await (async () => {
  // 1. cancel() bežiacej úlohy nesmie neskôr zvýšiť executed/by_layer
  let finishRunning;
  const p1 = createWorkerPool({maxWorkers: 1, pace: async () => true});
  const sub = p1.submit('k-run', () => new Promise(res => { finishRunning = res; }), {layer: 'detail'});
  await new Promise(r => setTimeout(r, 15));
  assert.equal(p1.cancel('k-run'), true);
  await assert.rejects(sub.promise, /cancelled/);
  finishRunning('late-ok');
  await new Promise(r => setTimeout(r, 15));
  assert.equal(p1.status().executed, 0, 'zrušená bežiaca úloha nesmie zvýšiť executed');
  assert.equal(p1.status().by_layer.detail || 0, 0, 'zrušená bežiaca úloha nesmie zvýšiť by_layer');
  assert.equal(p1.status().cancelled, 1);
  p1.stop();

  // 2. stop() musí zrušiť aj aktívne bežiace úlohy v inflight a odmietnuť ich sľub
  let finishActive;
  const p2 = createWorkerPool({maxWorkers: 1, pace: async () => true});
  const a1 = p2.submit('active-1', () => new Promise(res => { finishActive = res; }), {layer: 'detail'});
  const q1 = p2.submit('queued-1', async () => 'q');
  await new Promise(r => setTimeout(r, 15));
  p2.stop();
  await assert.rejects(a1.promise, /pool_stopped/);
  await assert.rejects(q1.promise, /pool_stopped/);
  finishActive('after-stop');
  await new Promise(r => setTimeout(r, 15));
  assert.equal(p2.status().executed, 0, 'úloha dobehnutá po stop() nesmie zvýšiť executed');

  // 3. Chyba funkcie úlohy začínajúca na "deadline" sa musí počítať do errors, nie zahodiť ako expired
  let fakeNow = 1000;
  const p3 = createWorkerPool({
    maxWorkers: 1,
    now: () => fakeNow,
    pace: async () => true,
  });
  const bad = p3.submit('bad-deadline-msg', async () => { throw new Error('deadline field missing'); });
  await assert.rejects(bad.promise, /deadline field missing/);
  assert.equal(p3.status().errors, 1, 'chyba z job.fn() so slovom deadline sa musí započítať do errors');
  assert.equal(p3.status().expired, 0);

  // Skutočná pool deadline po pace sa počíta ako expired, nie errors
  const p4 = createWorkerPool({
    maxWorkers: 1,
    now: () => fakeNow,
    pace: async () => { fakeNow += 50; return true; },
  });
  const exp = p4.submit('expired-after-pace', async () => 'ok', {deadline: 1010});
  await assert.rejects(exp.promise, /deadline_exceeded_after_pace/);
  assert.equal(p4.status().expired, 1);
  assert.equal(p4.status().errors, 0);
  p3.stop();
  p4.stop();

  // 4. Regresia: NaN priorita nesmie predbehnúť prioritu 1 (publish_verify) a NaN maxQueue nesmie vypnúť strop.
  let releaseHold;
  const holdP = new Promise(r => { releaseHold = () => r('h'); });
  const p5 = createWorkerPool({maxWorkers: 1, maxQueue: NaN, pace: async () => true});
  const order = [];
  const h = p5.submit('hold', () => holdP, {priority: 1});
  const jNan = p5.submit('nan', async () => { order.push('nan'); }, {priority: NaN});
  const jHi = p5.submit('hi', async () => { order.push('hi'); }, {priority: 1});
  releaseHold();
  await Promise.all([h.promise, jNan.promise, jHi.promise]);
  assert.deepEqual(order, ['hi', 'nan'], 'priorita 1 musí predbehnúť NaN prioritu');
  p5.stop();
})();

// ------------------------------------------------------------------ C3: overlap.mjs
{
  const plan = {
    boost: {nike: ['n-boost']},
    overlap: {
      nike: {
        signal_version: 2,
        stale: false,
        fixtures: {
          'n-hi': {bookmaker_count: 3, identity_provenance: 'verified_anchor', active_arb_candidate: false, compatible_market_families: 5, multiplier: 0.4675},
          'n-ov': {bookmaker_count: 2, identity_provenance: 'verified_registry', active_arb_candidate: false, compatible_market_families: 2, multiplier: 0.7},
          'n-diag': {bookmaker_count: 4, identity_provenance: 'diagnostic_high', active_arb_candidate: false, multiplier: 1.0},
        },
      },
    },
  };
  const snap = overlapSnapshot(plan, 'nike');
  assert.equal(overlapTier(snap, 'n-boost'), 'active_arb');
  assert.equal(overlapTier(snap, 'n-hi'), 'high_overlap');
  assert.equal(overlapTier(snap, 'n-ov'), 'overlap');
  assert.equal(overlapTier(snap, 'n-unmatched'), 'unmatched');
  // fuzzy/diagnostická zhoda (aj 4-knihová) nikdy nie je dôkaz prekrytia: žiadna akcelerácia
  assert.equal(overlapTier(snap, 'n-diag'), 'unmatched');
  assert.equal(overlapFactor(snap, 'n-diag'), 1);
  // kanonický server multiplier sa aplikuje priamo (verified-only, zahŕňa rodiny trhov)
  assert.equal(overlapFactor(snap, 'n-hi'), 0.4675);
  assert.equal(overlapFactor(snap, 'n-ov'), 0.7);
  assert.equal(overlapFactor(snap, 'n-boost'), 0.35, 'boost má podlahu active_arb aj bez multiplieru');
  // fallback zo vrstvy len pre overené záznamy bez server multiplieru
  const legacy = overlapSnapshot({overlap: {nike: {signal_version: 1, stale: false, fixtures: {
    x: {bookmaker_count: 3, identity_provenance: 'verified_anchor'},
    y: {bookmaker_count: 2, identity_provenance: 'diagnostic_high'},
  }}}}, 'nike');
  assert.equal(overlapFactor(legacy, 'x'), 0.55);
  assert.equal(overlapFactor(legacy, 'y'), 1, 'diagnostic bez multiplieru ostáva neutrálny');
  // zastaraný signál neakceleruje nič (boost je nezávislá spätná väzba)
  const stale = overlapSnapshot({overlap: {nike: {signal_version: 1, stale: true, fixtures: {
    x: {bookmaker_count: 3, identity_provenance: 'verified_anchor', multiplier: 0.4}}}}}, 'nike');
  assert.equal(overlapFactor(stale, 'x'), 1);
  assert.ok(priorityScore(snap, 'n-hi', {ageSec: 40, targetSec: 30}) > priorityScore(snap, 'n-unmatched', {ageSec: 40, targetSec: 240}));
  // Regresia: null snapshot a NaN ageSec/targetSec nesmú hádzať výnimku ani vrátiť NaN.
  assert.equal(overlapTier(null, 'x'), 'unmatched');
  assert.equal(overlapFactor(null, 'x'), 1);
  assert.ok(Number.isFinite(priorityScore(null, 'x', {ageSec: NaN, targetSec: NaN, startInSec: NaN})));
}

// ------------------------------------------------------------------ blocked.mjs & plan.mjs createVerifyPoller
await (async () => {
  assert.deepEqual(classifyResponseStatus(403), {blocked: true, reason: 403});
  assert.deepEqual(classifyResponseStatus(429), {blocked: true, reason: 429});
  assert.deepEqual(classifyResponseStatus(200, '<!doctype html><html><body>Cloudflare</body></html>'), {blocked: true, reason: 'challenge'});
  assert.deepEqual(classifyResponseStatus(200, '{"ok":true}'), {blocked: false, reason: null});

  const uploaded = [];
  await reportBlocked({now: () => 1000, upload: async x => uploaded.push(x)}, 'https://www.nike.sk', 429);
  assert.equal(uploaded.length, 1);
  assert.equal(uploaded[0].url, 'https://www.nike.sk/__surebet_blocked');
  assert.equal(uploaded[0].data.status, 429);
  const posted = [];
  let verifyCalls = 0;
  const poller = createVerifyPoller({
    site: 'nike',
    now: () => 1000,
    onVerify: async item => { verifyCalls++; return item.fixture_id === 'fx1'; },
    api: async (url, opts) => {
      if (url === '/api/ingest-verify') {
        return {ok: true, text: async () => JSON.stringify({by_site: {nike: [{request_id: 'r1', site: 'nike', fixture_id: 'fx1', deadline_at: 1005}]}})};
      }
      posted.push({url, body: JSON.parse(opts.body)});
      return {ok: true, text: async () => '{"ok":true}'};
    },
  });
  const res = await poller.pollOnce();
  assert.deepEqual(res, {polled: true, handled: 1});
  assert.equal(verifyCalls, 1);
  assert.deepEqual(posted, [{url: '/api/ingest-verify-result', body: {request_id: 'r1', ok: true}}]);
})();

console.log('test-shared-contracts.mjs: OK – všetky JS Wave 0 konformančné testy prešli');
