#!/usr/bin/env node
// Deterministic seeded offline chaos suite for Node.js AdaptiveRate, SYNOTtip guards,
// queue/pool/plan/budget infrastructure, and bookmaker CDP collector parsers/loops.
// Strictly offline & local (no live network, no Chrome, zero external packages).
//
// Usage:
//   node tools/fuzz/chaos_adaptive_rate.mjs [--seed 20261215] [--timelines 10000] [--fast] [--json-out report.json]

import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {performance} from 'node:perf_hooks';
import zlib from 'node:zlib';

import {AdaptiveRate, retryAfter, rateDisabled, restrictedStatus, statusOf} from '../bet365-cdp/adaptive-rate.mjs';
import {observeSynottipDocument} from '../bet365-cdp/synottip-document.mjs';
import {SynottipAuth401, deniedScope, initial401State} from '../bet365-cdp/synottip-auth401.mjs';
import {createQueue} from '../bet365-cdp/queue.mjs';
import {createWorkerPool} from '../bet365-cdp/pool.mjs';
import {createPlanGate, createDenialStore, createVerifyPoller, looksHtml, markerSite, receiverBlocks} from '../bet365-cdp/plan.mjs';
import {createBudgetPermit, admitType, feedBackground, centralBlocked, centralRateCfg} from '../bet365-cdp/browser-budget.mjs';
import {TransportTimer, wireTransportTiming} from '../bet365-cdp/transport-timing.mjs';
import {ResourceLedger} from '../bet365-cdp/resource-ledger.mjs';
import {overlapSnapshot, overlapTier, overlapFactor, priorityScore} from '../bet365-cdp/overlap.mjs';
import {
  TiposCollector, API as TIPOS_API, INIT_API, SITES, listBody as tiposListBody,
  eventCount, pageEvents, pageGames, detailContents, catalogueSports, availableGames, tokenOf, isOurs,
} from '../bet365-cdp/tipos.mjs';
import {NikeCollector, trimNike, menuSlugs, days as nikeDays} from '../bet365-cdp/nike.mjs';
import {FortunaCollector, trimFortuna} from '../bet365-cdp/fortuna.mjs';
import {trimDoxx} from '../bet365-cdp/doxx.mjs';
import {countMatches} from '../bet365-cdp/tipsport.mjs';
import {listScan, detailScan, detailCompleteness, scanForConfirmation, parseStart, looksSrl} from '../bet365-cdp/tipsport-cells.mjs';
import {MatchBook, ViewBook, planNext, pickDetail, pickLane} from '../bet365-cdp/tipsport-plan.mjs';
import {VerifyRegistry, parseVerifyRow} from '../bet365-cdp/tipsport-verify.mjs';
import {gatewayVerification, assertTipsportRoute, tipsportRetries} from '../bet365-cdp/tipsport-gateway.mjs';
import {StakeCollector, trimFixture, validRow, Q_DETAIL} from '../bet365-cdp/stake.mjs';
import {acceptOddsCapture, bindGeneration, createEpisodeClaimer, isStakeOddsItem, isStaleGeneration} from '../bet365-cdp/stake-lifecycle.mjs';
import {StandalonePlanner, listKey, matchesRoute} from '../bet365-cdp/core.mjs';

// --------------------------------------------------------------------------- CLI & Deterministic PRNG

function parseArgs(argv) {
  const opts = {seed: 20261215, timelines: null, fast: false, jsonOut: null};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--fast') opts.fast = true;
    else if (a === '--seed' && i + 1 < argv.length) opts.seed = Number(argv[++i]);
    else if (a === '--timelines' && i + 1 < argv.length) opts.timelines = Number(argv[++i]);
    else if (a === '--json-out' && i + 1 < argv.length) opts.jsonOut = argv[++i];
    else if (a === '--help' || a === '-h') {
      console.log('Usage: node tools/fuzz/chaos_adaptive_rate.mjs [--seed N] [--timelines N] [--fast] [--json-out FILE]');
      process.exit(0);
    } else {
      throw new Error(`Unknown CLI argument: ${a}`);
    }
  }
  if (!Number.isInteger(opts.seed)) throw new Error('--seed must be an integer');
  if (opts.timelines === null) opts.timelines = opts.fast ? 1500 : 10000;
  if (!Number.isInteger(opts.timelines) || opts.timelines < 10) {
    throw new Error('--timelines must be an integer >= 10');
  }
  return opts;
}

function makeRng(seed) {
  let state = (seed >>> 0) || 1;
  return {
    u32() {
      state = (state + 0x6d2b79f5) >>> 0;
      let t = Math.imul(state ^ (state >>> 15), 1 | state);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0);
    },
    next() { return this.u32() / 4294967296; },
    int(lo, hi) { return lo + Math.floor(this.next() * (hi - lo + 1)); },
    float(lo, hi) { return lo + this.next() * (hi - lo); },
    bool(p = 0.5) { return this.next() < p; },
    pick(arr) { return arr[this.int(0, arr.length - 1)]; },
    uuid() {
      const h = n => this.u32().toString(16).padStart(8, '0').slice(0, n);
      return `${h(8)}-${h(4)}-4${h(3)}-${['8','9','a','b'][this.int(0,3)]}${h(3)}-${h(8)}${h(4)}`;
    },
  };
}

function assertFiniteRate(rate, ctx) {
  for (const [k, v] of [
    ['current', rate.current],
    ['ceiling', rate.ceiling],
    ['floor', rate.floor],
    ['hard', rate.hard],
    ['initial', rate.initial],
    ['backoff', rate.backoff],
    ['since', rate.since],
    ['strikes', rate.strikes],
    ['baseline', rate.baseline],
    ['lastChange', rate.lastChange],
    ['limitAt', rate.limitAt],
    ['effective', rate.effective()],
  ]) {
    assert.ok(Number.isFinite(v), `${ctx}: ${k} must be finite, got ${v}`);
    assert.ok(v >= 0, `${ctx}: ${k} must be >= 0, got ${v}`);
  }
  assert.ok(rate.current <= rate.hard + 1e-9, `${ctx}: current ${rate.current} > hard ${rate.hard}`);
  if (rate.hard > 0) {
    assert.ok(rate.current >= rate.floor - 1e-9, `${ctx}: current ${rate.current} < floor ${rate.floor}`);
  }
  if (rate.limit !== null) {
    assert.ok(Number.isFinite(rate.limit) && rate.limit >= rate.floor - 1e-9 && rate.limit <= rate.hard + 1e-9,
      `${ctx}: limit out of bounds: ${rate.limit}`);
  }
  const snap = rate.snapshot();
  assert.ok(Number.isFinite(snap.current_rps) && Number.isFinite(snap.effective_rps), `${ctx}: snapshot non-finite`);
  if (snap.backoff_until !== null) {
    assert.ok(Number.isFinite(snap.backoff_until), `${ctx}: backoff_until non-finite`);
  }
  if (snap.utilization !== null) {
    assert.ok(Number.isFinite(snap.utilization) && snap.utilization >= 0 && snap.utilization <= 1, `${ctx}: bad utilization ${snap.utilization}`);
  }
}

// --------------------------------------------------------------------------- Track 1: AdaptiveRate Mixed Payload Classes

async function runTrack1MixedClasses(count, rng, failures) {
  const ratios = [5, 10, 15, 20, 35, 50, 65, 80, 90, 95];
  let checks = 0;
  for (let i = 0; i < count; i++) {
    const mode = i % 5;
    try {
      if (mode === 0) {
        // SynottipRate healthy mixed-class ratio sweep (5/95 .. 95/5) + random ratio flips
        let t = 100000 + rng.int(0, 50000), state = {};
        const col = new TiposCollector({
          site: SITES.synottip, networkPaced: true, now: () => t,
          load: () => state, save: patch => { state = {...state, ...patch}; },
        });
        const session = new EventEmitter(), rate = col.limiter;
        wireTransportTiming({session, col});
        let reqId = 0;
        const nWindows = rng.int(4, 10);
        const fbBase = rng.float(1100, 1750);
        const listBase = rng.float(75, 160);
        const detBase = rng.float(65, 145);
        for (let w = 0; w < nWindows; w++) {
          const fbPct = rng.pick(ratios);
          const total = rng.int(40, 100);
          const fbN = Math.max(1, Math.round(total * fbPct / 100));
          const rem = total - fbN;
          const detN = rng.bool(0.5) ? Math.floor(rem * rng.float(0.05, 0.3)) : 0;
          const listN = rem - detN;
          const start = Math.max(t, rate.backoff);
          const seq = [];
          for (let k = 0; k < fbN; k++) seq.push([28, Math.round(fbBase * rng.float(0.85, 1.2))]);
          for (let k = 0; k < listN; k++) seq.push([31, Math.round(listBase * rng.float(0.8, 1.25))]);
          for (let k = 0; k < detN; k++) seq.push(['detail', Math.round(detBase * rng.float(0.8, 1.25))]);
          for (let k = seq.length - 1; k > 0; k--) {
            const j = rng.int(0, k);
            [seq[k], seq[j]] = [seq[j], seq[k]];
          }
          for (let k = 0; k < seq.length; k++) {
            const id = String(++reqId);
            const [cat, ms] = seq[k];
            const url = SITES.synottip.origin + TIPOS_API + (cat === 'detail' ? 'GetWebStandardEventExt' : 'GetWebStandardEvents');
            const postData = cat === 'detail' ? '{"EventID":10}' : JSON.stringify(tiposListBody(cat, 0, 32, true, 0, 100, false));
            session.emit('Network.requestWillBeSent', {requestId: id, type: 'Fetch', timestamp: start, request: {method: 'POST', url, postData}});
            t = start + 900 * (k + 1) / seq.length;
            session.emit('Network.responseReceived', {requestId: id, response: {status: 200, timing: {requestTime: start + 1, sendStart: 0, receiveHeadersEnd: ms}}});
            rate.observe(start, 'ok', cat === 'detail' ? 'refresh' : 'discovery', rng.bool(0.5));
          }
          assertFiniteRate(rate, `synottip_mixed#${i}:w${w}`);
          assert.equal(rate.paused(), false, `synottip_mixed#${i}:w${w}: false pause on healthy 200s (fbPct=${fbPct}%, fb=${fbBase.toFixed(0)}ms, list=${listBase.toFixed(0)}ms)`);
          checks++;
        }
      } else if (mode === 1) {
        // SynottipRate low-sample minority class drift (5% football drifting slowly 1500->2700 or 5% lists at 260-300ms)
        let t = 200000, state = {};
        const col = new TiposCollector({
          site: SITES.synottip, networkPaced: true, now: () => t,
          load: () => state, save: patch => { state = {...state, ...patch}; },
        });
        const session = new EventEmitter(), rate = col.limiter;
        wireTransportTiming({session, col});
        let reqId = 0;
        const footballMinority = rng.bool(0.5);
        let pause300Streak = 0;
        for (let w = 0; w < 22; w++) {
          const start = Math.max(t, rate.backoff);
          const samples = footballMinority
            ? [
                ...Array.from({length: 5}, () => [28, Math.min(2800, 1500 + w * 90)]),
                ...Array.from({length: 95}, () => [31, 120]),
              ]
            : [
                ...Array.from({length: 95}, () => [28, 1500]),
                ...Array.from({length: 5}, () => [31, 280]),
              ];
          for (let k = 0; k < samples.length; k++) {
            const id = String(++reqId);
            const [cat, ms] = samples[k];
            const url = SITES.synottip.origin + TIPOS_API + 'GetWebStandardEvents';
            const postData = JSON.stringify(tiposListBody(cat, 0, 32, true, 0, 100, false));
            session.emit('Network.requestWillBeSent', {requestId: id, type: 'Fetch', timestamp: start, request: {method: 'POST', url, postData}});
            t = start + 900 * (k + 1) / samples.length;
            session.emit('Network.responseReceived', {requestId: id, response: {status: 200, timing: {requestTime: start + 1, sendStart: 0, receiveHeadersEnd: ms}}});
            rate.observe(start, 'ok', 'discovery', true);
          }
          assertFiniteRate(rate, `synottip_starve#${i}:w${w}`);
          if (rate.backoff - t >= 299) pause300Streak++;
          else pause300Streak = 0;
          checks++;
        }
        // Must NEVER be permanently trapped in 300s pause loop on healthy 200s within floor budget
        assert.ok(pause300Streak < 5,
          `synottip_starve#${i} (${footballMinority ? 'fb5%' : 'lists5%'}): stuck in 5-min pause loop (streak=${pause300Streak}, refs=${JSON.stringify(rate.references)})`);
      } else if (mode === 2) {
        // Base AdaptiveRate non-transportTimed with mixed discovery (slow 1200-1800ms) vs refresh (fast 80-150ms) across 5/95..95/5
        let t = 50000, state = {};
        const d = {
          now: () => t, sleep: async ms => { t += ms / 1000; },
          load: () => state, save: p => { state = {...state, ...p}; },
          cfg: {nike_initial_rps: 2, nike_adaptive_ceiling_rps: 4, nike_hard_max_rps: 10, nike_rate_window_sec: 60},
        };
        const rate = new AdaptiveRate(d, 'nike', 2, 1, 10);
        const discMs = rng.float(1100, 1800);
        const refMs = rng.float(70, 150);
        for (let w = 0; w < 8; w++) {
          const discPct = w === 0 ? 5 : rng.pick(ratios);
          const total = rng.int(40, 80);
          const discN = Math.max(1, Math.round(total * discPct / 100));
          const start = Math.max(t, rate.backoff);
          for (let k = 0; k < total; k++) {
            t = start + 61 * (k + 1) / total;
            const isDisc = k < discN;
            const ms = (isDisc ? discMs : refMs) * rng.float(0.85, 1.15);
            rate.observe(t - ms / 1000, 'ok', isDisc ? 'discovery' : 'refresh', true);
          }
          assertFiniteRate(rate, `base_mixed_kind#${i}:w${w}`);
          assert.equal(rate.paused(), false, `base_mixed_kind#${i}:w${w}: false pause on healthy mixed discovery(${discMs.toFixed(0)}ms)/refresh(${refMs.toFixed(0)}ms) at ${discPct}%`);
          checks++;
        }
      } else if (mode === 3) {
        // Base AdaptiveRate transportTimed with explicit class tags (football vs lists) across 5/95..95/5 + restart
        let t = 80000, state = {};
        const mkRate = () => {
          const r = new AdaptiveRate({
            now: () => t, sleep: async ms => { t += ms / 1000; },
            load: () => state, save: p => { state = {...state, ...p}; },
            cfg: {stake_initial_rps: 1, stake_adaptive_ceiling_rps: 2, stake_hard_max_rps: 5, stake_rate_window_sec: 60},
          }, 'stake', 1, 1, 5);
          r.useTransportTiming();
          return r;
        };
        let rate = mkRate();
        const fbMs = rng.float(1200, 1800);
        const fastMs = rng.float(80, 140);
        for (let w = 0; w < 8; w++) {
          if (w === 4) rate = mkRate(); // restart hydration mid-session
          const fbPct = w === 0 ? 5 : w === 1 ? 95 : rng.pick(ratios);
          const total = rng.int(40, 80);
          const fbN = Math.max(1, Math.round(total * fbPct / 100));
          const start = Math.max(t, rate.backoff);
          for (let k = 0; k < total; k++) {
            t = start + 61 * (k + 1) / total;
            const isFb = k < fbN;
            const ms = (isFb ? fbMs : fastMs) * rng.float(0.85, 1.15);
            rate.recordTransportTiming(rng.float(0, 200), ms, isFb ? 'football' : 'lists');
            rate.observe(start, 'ok', 'discovery', true);
          }
          assertFiniteRate(rate, `base_mixed_transport#${i}:w${w}`);
          assert.equal(rate.paused(), false, `base_mixed_transport#${i}:w${w}: false pause on healthy mixed classes (fbPct=${fbPct}%)`);
          checks++;
        }
      } else {
        // SynottipRate quiet-weekday -> normal-weekend catalog recovery + unknown/null class safety
        let t = 300000, state = {};
        const col = new TiposCollector({
          site: SITES.synottip, networkPaced: true, now: () => t,
          load: () => state, save: patch => { state = {...state, ...patch}; },
        });
        const rate = col.limiter;
        rate.useTransportTiming();
        // Adversarial class keys must not crash SynottipRate.recordTransportTiming
        for (const weirdKey of [null, undefined, '', 'unknown_cls', '__proto__', 'constructor', 'toString']) {
          rate.recordTransportTiming(10, 100, weirdKey);
        }
        assertFiniteRate(rate, `synottip_weird_key#${i}`);
        // Also test quiet -> normal recovery on 5% football
        for (let w = 0; w < 8; w++) {
          const start = Math.max(t, rate.backoff);
          for (let k = 0; k < 50; k++) {
            t = start + 900 * (k + 1) / 50;
            rate.recordTransportTiming(5, k < 25 ? 850 : 100, k < 25 ? 'football' : 'lists');
            rate.observe(start, 'ok', 'discovery', false);
          }
        }
        let maxPauseStreak = 0, curStreak = 0;
        for (let w = 0; w < 22; w++) {
          const start = Math.max(t, rate.backoff);
          for (let k = 0; k < 100; k++) {
            t = start + 900 * (k + 1) / 100;
            rate.recordTransportTiming(5, k < 5 ? 1600 : 100, k < 5 ? 'football' : 'lists');
            rate.observe(start, 'ok', 'discovery', false);
          }
          if (rate.backoff - t >= 299) { curStreak++; maxPauseStreak = Math.max(maxPauseStreak, curStreak); }
          else curStreak = 0;
        }
        assert.ok(maxPauseStreak < 5, `synottip_weekend_recovery#${i}: stuck in 5-min pause loop (streak=${maxPauseStreak})`);
        checks++;
      }
    } catch (err) {
      failures.push({track: 'adaptive_rate_mixed_classes', timeline: i, mode, error: err.message});
    }
  }
  return {timelines: count, checks};
}

// --------------------------------------------------------------------------- Track 2: AdaptiveRate Overload, Clock Jumps & Edge Inputs

async function runTrack2OverloadAndEdges(count, rng, failures) {
  let checks = 0;
  const badRetries = [
    null, undefined, '', '   ', 'garbage', '-5', '-100', '+60', '10.5', '12.31',
    'NaN', 'Infinity', '-Infinity', '99999999999999999999', '9'.repeat(400),
    'Fri, 31 Dec 9999 23:59:59 GMT', 'Thu, 01 Jan 1970 00:00:00 GMT',
    '0', '15', '120', '3600',
  ];
  for (let i = 0; i < count; i++) {
    const mode = i % 6;
    try {
      if (mode === 0) {
        // retryAfter torture & direct NaN/Inf/negative retry to observe/rateLimited/brake/restrict
        const now = rng.pick([1000, 1796643300, 0, 50000]);
        for (const raw of badRetries) {
          const s = retryAfter(raw, now);
          assert.ok(Number.isFinite(s) && s >= 0 && s <= 86400,
            `retryAfter(${JSON.stringify(raw)}, ${now}) out of safe range: ${s}`);
          if (raw === '-5' || raw === '-100' || raw === '+60' || raw === '10.5' || raw === '12.31') {
            assert.equal(s, 0, `retryAfter(${JSON.stringify(raw)}, ${now}) misparsed as date: ${s}`);
          }
          checks++;
        }
        let t = 5000, state = {};
        const rate = new AdaptiveRate({
          now: () => t, sleep: async ms => { t += ms / 1000; },
          load: () => state, save: p => { state = {...state, ...p}; },
          cfg: {nike_initial_rps: 2, nike_adaptive_ceiling_rps: 4, nike_hard_max_rps: 10, nike_rate_window_sec: 60},
        }, 'nike', 2, 1, 10);
        const evilRetry = rng.pick([NaN, Infinity, -Infinity, -50, 'bad', undefined, null, 0, 45]);
        if (rng.bool(0.5)) {
          rate.rateLimited(t, 'discovery', evilRetry);
          assert.equal(rate.paused(), true, `rateLimited(retry=${String(evilRetry)}) must fail-closed (paused)`);
        } else {
          for (let k = 0; k < 3; k++) rate.observe(t, 'transient', 'refresh', true, evilRetry);
          assert.equal(rate.paused(), true, `3x transient(retry=${String(evilRetry)}) must fail-closed (paused)`);
        }
        assertFiniteRate(rate, `evil_retry#${i}`);
        assert.ok(rate.backoff <= t + 86400 + 300, `backoff runaway: ${rate.backoff - t}`);
        // Also test restrict with NaN/Inf cap and until
        rate.restrict(t, 'refresh', rng.pick([NaN, Infinity, -1, 0.5]), rng.pick([NaN, Infinity, t + 1800]));
        assertFiniteRate(rate, `evil_restrict#${i}`);
        checks++;
      } else if (mode === 1) {
        // Genuine overload: 5xx bursts, 429, timeouts, same-class latency spikes MUST throttle/back off
        let t = 10000, state = {};
        const rate = new AdaptiveRate({
          now: () => t, sleep: async ms => { t += ms / 1000; },
          load: () => state, save: p => { state = {...state, ...p}; },
          cfg: {tipsport_initial_rps: 2, tipsport_adaptive_ceiling_rps: 4, tipsport_hard_max_rps: 8, tipsport_rate_window_sec: 60},
        }, 'tipsport', 2, 1, 8);
        const kind = rng.pick(['5xx_streak', '5xx_window', '429', '302_redirect', 'timeout_streak', 'same_class_spike']);
        const before = rate.current;
        if (kind === '5xx_streak') {
          const st = rng.pick([500, 502, 503, 504]);
          assert.equal(statusOf(st), 'transient');
          for (let k = 0; k < 3; k++) { t += 0.5; rate.observe(t - 0.1, statusOf(st), 'refresh', true, 0); }
          assert.equal(rate.paused(), true, '5xx streak must pause');
          assert.ok(rate.current < before, '5xx streak must lower current');
        } else if (kind === '5xx_window') {
          for (let k = 0; k < 40; k++) {
            t += 1.6;
            rate.observe(t - 0.05, k < 3 ? 'transient' : 'ok', 'refresh', true, 0);
            if (rate.paused()) break;
          }
          assert.equal(rate.paused(), true, '>=5% transient window must pause');
          assert.ok(rate.current < before, '>=5% transient window must lower current');
        } else if (kind === '429') {
          const rSec = rng.pick([0, 30, 60, 120]);
          rate.rateLimited(t, 'discovery', rSec);
          assert.equal(rate.paused(), true, '429 must pause');
          assert.ok(rate.backoff >= t + Math.max(5, rSec), '429 must respect backoff/retry');
          assert.ok(rate.limit !== null && rate.limit < before, '429 must learn lower limit');
          const after1 = rate.current, lim1 = rate.limit, str1 = rate.strikes;
          // Concurrent 429 during pause must not double-cut
          t += 1;
          rate.rateLimited(t, 'discovery', 5);
          assert.equal(rate.current, after1);
          assert.equal(rate.limit, lim1);
          assert.equal(rate.strikes, str1);
        } else if (kind === '302_redirect') {
          // 302 redirect restricts collector fail-closed without NaN/negative rate or blockedUntil
          assert.equal(restrictedStatus(429), true);
          assert.equal(restrictedStatus(403), true);
          assert.equal(restrictedStatus('challenge'), true);
          assert.equal(restrictedStatus(200), false);
          rate.restrict(t, 'discovery', before * 0.5, t + 1800);
          assert.ok(rate.current < before, '302 redirect restrict must lower rate');
          assert.ok(state.blockedUntil >= t + 1800, '302 redirect restrict must persist blockedUntil');
          assert.equal(rate.adjustments.at(-1)?.reason, 'access_restricted');
        } else if (kind === 'timeout_streak') {
          assert.equal(statusOf(0), 'transient');
          for (let k = 0; k < 3; k++) { t += 1; rate.observe(t - 1, statusOf(0), 'discovery', true, 0); }
          assert.equal(rate.paused(), true, 'timeout streak must pause');
        } else {
          // Establish mixed classes first, then spike ONE class -> MUST brake!
          for (let w = 0; w < 2; w++) {
            const s0 = t;
            for (let k = 0; k < 60; k++) {
              t = s0 + 61 * (k + 1) / 60;
              const isDisc = k < 30;
              rate.observe(t - (isDisc ? 1.2 : 0.1), 'ok', isDisc ? 'discovery' : 'refresh', false);
            }
          }
          const preSpike = rate.current;
          const s1 = t;
          const spikeDisc = rng.bool(0.5);
          for (let k = 0; k < 60; k++) {
            t = s1 + 61 * (k + 1) / 60;
            const isDisc = k < 5; // even at 5/60 minority!
            const lat = isDisc ? (spikeDisc ? 3.5 : 1.2) : (spikeDisc ? 0.1 : 0.45);
            rate.observe(t - lat, 'ok', isDisc ? 'discovery' : 'refresh', false);
          }
          assert.equal(rate.paused(), true, `same-class spike (${spikeDisc ? 'discovery minority' : 'refresh'}) must brake`);
          assert.ok(rate.current < preSpike, 'same-class spike must reduce rate');
        }
        assertFiniteRate(rate, `overload_${kind}#${i}`);
        checks++;
      } else if (mode === 2) {
        // Backward & forward wall-clock jumps during pace(), active window, and active backoff
        let t = 50000, sleeps = 0, sleptMs = 0, state = {};
        const rate = new AdaptiveRate({
          now: () => t,
          sleep: async ms => {
            assert.ok(Number.isFinite(ms) && ms >= 0 && ms <= 60_000, `bad sleep ms: ${ms}`);
            sleeps++; sleptMs += ms; t += ms / 1000;
          },
          load: () => state, save: p => { state = {...state, ...p}; },
          cfg: {nike_initial_rps: 2, nike_adaptive_ceiling_rps: 4, nike_hard_max_rps: 10, nike_rate_window_sec: 60},
        }, 'nike', 2, 1, 10);
        assert.equal(await rate.pace(() => false), true);
        // Jump wall clock BACKWARD by 60..3600s!
        const jumpBack = rng.pick([10, 120, 1800, 3600]);
        t -= jumpBack;
        sleeps = 0; sleptMs = 0;
        assert.equal(await rate.pace(() => false), true);
        // Pace must wait at most ~1 interval (500ms at 2 rps), NOT jumpBack seconds!
        assert.ok(sleptMs <= 2000, `backward clock jump (-${jumpBack}s) stalled pace() for ${sleptMs}ms!`);
        // Now trigger a 10s backoff, then jump backward 1800s -> remaining backoff must stay ~10s, NOT 1810s and NOT 0s!
        rate.observe(t, 'transient', 'refresh', false, 10);
        assert.equal(rate.paused(), true);
        t -= jumpBack;
        assert.equal(rate.paused(), true, `backward jump during backoff must stay fail-closed (not wipe backoff)`);
        assert.ok(rate.backoff - t <= 12, `backward jump during backoff must not extend pause to ${rate.backoff - t}s`);
        // Advance past backoff and check window closes cleanly within windowSec
        t = rate.backoff + 1;
        assert.equal(rate.paused(), false);
        const start = t;
        for (let k = 0; k < 25; k++) {
          t = start + 61 * (k + 1) / 25;
          rate.observe(t - 0.05, 'ok', 'refresh', false);
        }
        // Now forward jump +3600s mid-request: must not poison baseline to 3.6e6 ms or NaN
        const reqStart = t;
        t += 3600;
        rate.observe(reqStart, 'ok', 'refresh', false);
        assertFiniteRate(rate, `clock_jump#${i}`);
        assert.ok(rate.baseline <= 60000, `forward jump poisoned baseline: ${rate.baseline}`);
        checks++;
      } else if (mode === 3) {
        // Zero / NaN / Infinity / -Infinity / negative latency, startedAt, queueWait, background, margin
        let t = 20000;
        const rate = new AdaptiveRate({
          now: () => t, sleep: async ms => { t += ms / 1000; },
          load: () => ({}), save: () => {},
          cfg: {stake_initial_rps: 1, stake_adaptive_ceiling_rps: 2, stake_hard_max_rps: 5, stake_rate_window_sec: 60},
        }, 'stake', rng.pick([1, NaN, -5]), rng.pick([1, NaN, 0, -2, Infinity]), rng.pick([5, NaN, Infinity]));
        if (rng.bool(0.5)) rate.useTransportTiming();
        for (const bg of [0, -5, NaN, Infinity, -Infinity, 'bad', 0.2, 0]) rate.setBackground(bg);
        for (let k = 0; k < 30; k++) {
          t += 2.5;
          const badLat = rng.pick([0, -10, NaN, Infinity, -Infinity, 50, 100]);
          const badQ = rng.pick([0, -5, NaN, Infinity, -Infinity, 10]);
          rate.recordTransportTiming(badQ, badLat, rng.pick([undefined, null, 'a', 'b']));
          const badStart = rng.pick([t, t + 50, t - 0.05, NaN, Infinity, -Infinity, null, undefined]);
          rate.observe(badStart, 'ok', rng.pick(['refresh', 'discovery', null, undefined]), rng.bool(0.5), rng.pick([0, NaN, -1]));
        }
        assertFiniteRate(rate, `bad_latencies#${i}`);
        checks++;
      } else if (mode === 4) {
        // Corrupted / stale persisted state hydration
        let t = 40000;
        const junk = [null, undefined, '', '   ', 'corrupt', false, true, [], [10], {}, NaN, Infinity, -Infinity, -999, 1e18, 3.7];
        const saved = rng.bool(0.1) ? rng.pick([null, 'bad', [], 42]) : {
          cap: rng.pick(junk),
          adaptive_rate: rng.bool(0.1) ? rng.pick([null, 'bad', []]) : {
            current: rng.pick(junk),
            ceiling: rng.pick(junk),
            backoff: rng.pick(junk),
            strikes: rng.pick(junk),
            baseline: rng.pick(junk),
            limit: rng.pick(junk),
            limitAt: rng.pick(junk),
            lastChange: rng.pick(junk),
            adjustments: rng.pick([null, 'bad', [null, {}, {reason: 'latency', at: NaN, from: 1, to: 1, ceiling: 1}], [{reason: 'latency', at: 100, from: 1, to: 0.75, ceiling: 1}]]),
            classBaselines: rng.pick([null, 'bad', [], {refresh: NaN, discovery: -5, __proto__: 100, ok: 200}]),
          },
          synottip_latency: rng.pick([null, 'bad', {football: NaN, lists: -1, detail: Infinity}]),
        };
        const cfg = {
          nike_initial_rps: rng.pick([1, 2, false, '  ', NaN, null]),
          nike_hard_max_rps: rng.pick([2, 5, false, '  ', NaN, null]),
          nike_adaptive_ceiling_rps: rng.pick([2, 4, true, [], NaN]),
          nike_rate_window_sec: rng.pick([60, 0, -10, NaN, '  ']),
        };
        const rate = new AdaptiveRate({now: () => t, sleep: async ms => { t += ms / 1000; }, load: () => saved, save: () => {}, cfg}, 'nike', 1, 1, 5);
        assertFiniteRate(rate, `corrupt_hydrate#${i}`);
        assert.ok(Number.isInteger(rate.strikes) && rate.strikes >= 0 && rate.strikes <= 8, `bad strikes: ${rate.strikes}`);
        assert.ok(rate.backoff <= t + 86400, `corrupt persisted backoff not bounded: ${rate.backoff - t}`);
        assert.ok(rate.lastChange <= t && rate.limitAt <= t, `future lastChange/limitAt: ${rate.lastChange}, ${rate.limitAt}`);
        // Also hydrate SynottipRate with corrupted state
        const scol = new TiposCollector({site: SITES.synottip, networkPaced: true, now: () => t, load: () => saved, save: () => {}, cfg: {}});
        assertFiniteRate(scol.limiter, `corrupt_synottip_hydrate#${i}`);
        // Also check rateDisabled with whitespace/boolean cfg
        assert.equal(rateDisabled({x_hard_max_rps: '   '}, 'x'), false, 'whitespace hard_max_rps must fall back, not disable');
        assert.equal(rateDisabled({x_hard_max_rps: false}, 'x'), false, 'boolean false hard_max_rps must fall back, not disable');
        assert.equal(rateDisabled({x_hard_max_rps: 0}, 'x'), true, 'explicit 0 hard_max_rps must disable');
        checks++;
      } else {
        // Concurrent pace() contention under dynamic background/pause/off changes
        let t = 60000;
        let off = false;
        const rate = new AdaptiveRate({
          now: () => t,
          sleep: async ms => {
            assert.ok(Number.isFinite(ms) && ms >= 0 && ms <= 60_000);
            await Promise.resolve();
            t += ms / 1000;
          },
          load: () => ({}), save: () => {},
          cfg: {fortuna_initial_rps: 4, fortuna_adaptive_ceiling_rps: 4, fortuna_hard_max_rps: 4, fortuna_rate_window_sec: 60},
        }, 'fortuna', 4, 1, 4);
        const starts = [];
        const waiters = Array.from({length: 6}, (_, idx) => (async () => {
          const ok = await rate.pace(() => off);
          if (ok) starts.push(t);
          if (idx === 3 && rng.bool(0.4)) off = true;
        })());
        await Promise.all(waiters);
        for (let k = 1; k < starts.length; k++) {
          assert.ok(starts[k] - starts[k - 1] >= 0.25 - 1e-6, `pace violated spacing: ${starts[k] - starts[k - 1]}`);
        }
        assertFiniteRate(rate, `concurrent_pace#${i}`);
        checks++;
      }
    } catch (err) {
      failures.push({track: 'adaptive_rate_overload_and_edges', timeline: i, mode, error: err.message});
    }
  }
  return {timelines: count, checks};
}

// --------------------------------------------------------------------------- Track 3: SYNOTtip Document & Auth401 Guard

async function runTrack3SynottipGuards(count, rng, failures, tmpRoot) {
  let checks = 0;
  const origin = 'https://sport.synottip.sk';
  const authDir = path.join(tmpRoot, 'auth401');
  fs.mkdirSync(authDir, {recursive: true});

  for (let i = 0; i < count; i++) {
    const slot = i % 15;
    const mode = slot < 9 ? 0 : slot < 13 ? 3 : slot === 13 ? 1 : 2;
    try {
      if (mode === 0) {
        // synottip-document.mjs: adversarial redirects, headers, malformed events, secret leak check
        const secret = `SECRET_CANARY_${i}_${rng.u32()}`;
        const s = new EventEmitter(), reports = [];
        observeSynottipDocument(s, 'main', origin, row => reports.push(row));

        // Emit noisy/malformed events first (must NOT throw, must NOT consume capture)
        for (const junk of [
          null, undefined, {}, {frameId: 'main'}, {frameId: 'main', resourceType: 'Document', request: null},
          {frameId: 'iframe', resourceType: 'Document', request: {method: 'GET', url: origin + '/'}, responseStatusCode: 302},
          {frameId: 'main', resourceType: 'Fetch', request: {method: 'GET', url: origin + '/'}, responseStatusCode: 302},
          {frameId: 'main', resourceType: 'Document', request: {method: 'POST', url: origin + '/'}, responseStatusCode: 302},
          {frameId: 'main', resourceType: 'Document', request: {method: 'GET', url: origin + '/'}, responseStatusCode: undefined},
        ]) {
          s.emit('Fetch.requestPaused', junk, null);
        }
        assert.equal(reports.length, 0, 'noise/malformed events must not trigger capture');

        const urlChoices = [
          `/sk/login?token=${secret}#frag_${secret}`,
          `/reset/${secret}/extra`,
          `/live/${secret}/987654321`,
          `/zapas/${secret}`,
          `/sk/kurzy/${secret}/sub`,
          `https://user:${secret}@www.synottip.sk:43210/en/login?a=${secret}`,
          `//${secret}.evil.example/sk/login`,
          `javascript:${secret}`,
          `data:text/html,${secret}`,
          `/bad\r\nX-Injected: ${secret}`,
          `/bad%zz/${secret}`,
          `/sk/%252F${secret}/offline`,
          `/maintenance`.repeat(200) + `/${secret}`,
          `/sk/najtipovanejsie?consent=${secret}`,
          `/challenge?ray=${secret}`,
          `http://sport.synottip.sk/udrzba/${secret}`,
          `https://sport.synottip.sk/prihlasenie`,
          '', null, 12345, '/'.repeat(9000),
        ];
        const loc = rng.pick(urlChoices);
        const cfVal = rng.pick(['challenge', 'Challenge', ' CHALLENGE ', 'none', null, 123]);
        const expectChallenge = typeof cfVal === 'string' && cfVal.trim().toLowerCase() === 'challenge';
        const ctVal = rng.pick(['text/html; charset=utf-8; x=' + secret, 'application/json', 'application/octet-stream', null, 123, '']);
        const rawHeaders = [
          null,
          undefined,
          {name: null, value: secret},
          {name: 123, value: secret},
          {name: 'LoCaTiOn', value: loc},
          ...(rng.bool(0.15) ? [{name: 'location', value: '/sk/login'}] : []),
          {name: 'Content-Type', value: ctVal},
          {name: 'Set-Cookie', value: `sid=${secret}`},
          {name: 'Retry-After', value: rng.pick(['120', '-5', 'garbage', '99999999999', null])},
          ...(cfVal !== 'none' ? [{name: 'CF-Mitigated', value: cfVal}] : []),
        ];
        const status = rng.pick([200, 301, 302, 303, 307, 308, 401, 403, 429, 503]);
        // Burst of 302s: only the first root Document response is reported
        for (let burst = 0; burst < 3; burst++) {
          s.emit('Fetch.requestPaused', {
            frameId: 'main', resourceType: 'Document', responseStatusCode: status,
            request: {method: 'GET', url: origin + '/', headers: {Cookie: `tok=${secret}`}},
            responseHeaders: rawHeaders,
          }, null);
        }
        assert.equal(reports.length, 1, `document#${i}: must report exactly once`);
        const rep = reports[0];
        const serialized = JSON.stringify(rep);
        assert.ok(!serialized.includes(secret), `document#${i}: SECRET LEAKED in report: ${serialized}`);
        assert.equal(rep.challenge, expectChallenge, `document#${i}: challenge mismatch for CF-Mitigated=${JSON.stringify(cfVal)}`);
        assert.ok(Number.isFinite(rep.retry_after_s) && rep.retry_after_s >= 0 && rep.retry_after_s <= 86400,
          `document#${i}: bad retry_after_s=${rep.retry_after_s}`);
        if (rep.location !== null) {
          assert.ok(rep.location.length <= 160, `document#${i}: location too long (${rep.location.length})`);
        }
        checks++;
      } else if (mode === 1) {
        // SynottipAuth401 rolling 5-minute 10-401 policy: expiration, dedup, restart, non-401 rejection, corrupt inputs
        const file = path.join(authDir, `a_${i % 64}.json`);
        fs.writeFileSync(file, JSON.stringify(initial401State()), {mode: 0o600});
        let t = 50000;
        let guard = new SynottipAuth401(file, () => t);
        const mkEvt = (cat, at = t, status = 401, id = rng.uuid()) => ({
          id, at, status,
          scope: deniedScope('GetWebStandardEvents', {CategoryID: String(cat)}),
          operation: 'GetWebStandardEvents', category: cat, skip: 0, top: 100, mode: 'full', game_ids: 5,
        });
        // Non-string UUID/scope or non-401 must ALWAYS throw and never mutate state
        assert.throws(() => deniedScope('GetWebStandardEvents', null));
        assert.throws(() => guard.record({...mkEvt(28), id: [rng.uuid()]}, 0));
        assert.throws(() => guard.record({...mkEvt(28), status: rng.pick([200, 403, 407, 429, 500, 503, 'challenge'])}, 0));

        // Simulate randomized timeline with expirations, duplicates, restarts, and threshold crossing
        const activeTimes = [];
        let shouldBeStopped = false;
        const steps = rng.int(12, 24);
        for (let step = 0; step < steps; step++) {
          t += rng.int(1, 55);
          if (rng.bool(0.25)) guard = new SynottipAuth401(file, () => t); // restart reload
          const liveBefore = activeTimes.filter(ts => ts > t - 300);
          assert.equal(guard.snapshot().count, liveBefore.length, `auth401#${i}:s${step}: rolling count mismatch`);
          assert.equal(guard.stopped, shouldBeStopped, `auth401#${i}:s${step}: stopped mismatch before record`);

          const cat = 10 + step;
          const evt = mkEvt(cat, t);
          const retry = rng.bool(0.2) ? rng.int(5, 60) : 0;
          const res = guard.record(evt, retry, 15);
          // Duplicate replay (including uppercase UUID!) must return 'duplicate' and NOT increment count
          const dupId = rng.bool(0.5) ? evt.id.toUpperCase() : evt.id;
          assert.equal(guard.record({...evt, id: dupId}, retry, 15), 'duplicate', `auth401#${i}:s${step}: duplicate not deduplicated`);

          activeTimes.push(t);
          const liveAfter = activeTimes.filter(ts => ts > t - 300);
          if (!shouldBeStopped && liveAfter.length >= 10) {
            assert.equal(res, 'stop', `auth401#${i}:s${step}: 10th 401 within 300s MUST trigger stop`);
            shouldBeStopped = true;
          } else {
            assert.equal(res, 'observe', `auth401#${i}:s${step}: expected observe, got ${res}`);
          }
          assert.equal(guard.stopped, shouldBeStopped);
          checks++;
        }
        // Expiration after 301s must NEVER clear permanent STOP once tripped
        t += 301;
        assert.equal(guard.snapshot().count, 0);
        assert.equal(guard.stopped, shouldBeStopped, `auth401#${i}: expiration must not clear permanent STOP`);
        checks++;
      } else if (mode === 2) {
        // End-to-end TiposCollector (SYNOTtip) mixed 401/403/429/5xx/302/HTML-200 rolling window
        const file = path.join(authDir, `col_${i % 64}.json`);
        fs.writeFileSync(file, JSON.stringify(initial401State()), {mode: 0o600});
        let t = 70000;
        const auth401 = new SynottipAuth401(file, () => t);
        const uploaded = [];
        let nextResp = {s: 200, t: JSON.stringify({Result: 1, Token: 'tok-local-only'})};
        const col = new TiposCollector({
          site: SITES.synottip, networkPaced: true, auth401, now: () => t, sleep: async ms => { t += ms / 1000; },
          cfg: {synottip_sports: [28, 31, 2, 41]}, load: () => ({}), save: () => {}, plan: () => ({}),
          upload: async x => uploaded.push(x),
          evalAsync: async () => JSON.stringify(nextResp),
        });
        // Bootstrap session cleanly
        col.session = {tok: 'tok-local', lang: 17};
        // Mix 500, 503, invalid JSON, 200 OK, and 1..9 401s — none of the non-401s may increment auth401!
        let genuine401 = 0;
        for (let k = 0; k < 14; k++) {
          t += 5;
          const roll = k < 9 ? (k % 2 === 0 ? '401' : rng.pick(['503', '200_ok', '200_bad_json'])) : '401';
          if (roll === '401') {
            nextResp = {s: 401, id: rng.uuid(), at: t, retry: null, mime: 'application/json', correlation: null};
            await col._issue('GetWebStandardEvents', {CategoryID: String(100 + k)}, 'discovery', false);
            genuine401++;
            assert.equal(auth401.snapshot().count, genuine401);
            if (genuine401 < 10) {
              assert.equal(auth401.stopped, false, `col401#${i}: stopped early at ${genuine401}`);
            } else {
              assert.equal(auth401.stopped, true, `col401#${i}: failed to stop at 10`);
              assert.equal(col.blocked(), true);
              break;
            }
          } else if (roll === '503') {
            nextResp = {s: 503, retry: null};
            await col._issue('GetWebStandardEvents', {CategoryID: String(100 + k)}, 'discovery', false);
            assert.equal(auth401.snapshot().count, genuine401, '503 must not count as 401');
          } else if (roll === '200_ok') {
            nextResp = {s: 200, t: JSON.stringify({Result: 1, ReturnValue: 'CgAYAA=='})};
            const res = await col._issue('GetWebStandardEvents', {CategoryID: String(100 + k)}, 'discovery', false);
            if (res) res.settle('ok');
            assert.equal(auth401.snapshot().count, genuine401);
          } else {
            nextResp = {s: 200, t: '{broken json'};
            await col._issue('GetWebStandardEvents', {CategoryID: String(100 + k)}, 'discovery', false);
            assert.equal(auth401.snapshot().count, genuine401);
          }
          // Unpause transient backoff if needed so we keep testing 401 policy
          if (col.limiter.paused()) t = col.limiter.backoff + 1;
        }
        // Now test a separate instance with immediate terminal status (403/407/429/redirect/challenge)
        const file2 = path.join(authDir, `term_${i % 64}.json`);
        fs.writeFileSync(file2, JSON.stringify(initial401State()), {mode: 0o600});
        const auth2 = new SynottipAuth401(file2, () => t);
        const termStatus = rng.pick([403, 407, 429, 'redirect', 'challenge']);
        const col2 = new TiposCollector({
          site: SITES.synottip, networkPaced: true, auth401: auth2, now: () => t, sleep: async ms => { t += ms / 1000; },
          cfg: {}, load: () => ({}), save: () => {}, plan: () => ({}), upload: async () => {},
          evalAsync: async () => JSON.stringify({s: termStatus, retry: termStatus === 429 ? '1800' : null}),
        });
        await col2._issue('GetWebStandardEvents', {CategoryID: '28'}, 'discovery', false);
        assert.equal(auth2.snapshot().count, 0, `${termStatus} must not increment 401 counter`);
        assert.equal(col2.blocked(), true, `${termStatus} must block immediately`);
        checks++;
      } else {
        // mode === 3: SYNOTtip non-401 terminal restrictions, corrupt persisted auth401 fail-closed & invalid scope/status rejection
        const file = path.join(authDir, `ro_${i % 32}.json`);
        fs.writeFileSync(file, JSON.stringify(initial401State()), {mode: 0o600});
        let t = 70000 + i;
        const auth = new SynottipAuth401(file, () => t);
        assert.throws(() => deniedScope('GetWebStandardEvents', rng.pick([null, undefined, {}, {CategoryID: 'bad'}])));
        assert.throws(() => auth.record(rng.pick([null, undefined, 'bad']), 0));
        const badStatus = rng.pick([200, 302, 403, 407, 429, 500, 503, 'challenge', 0]);
        assert.throws(() => auth.record({
          id: rng.uuid(), at: t, status: badStatus,
          scope: deniedScope('GetWebStandardEvents', {CategoryID: '28'}),
          operation: 'GetWebStandardEvents', category: 28, skip: 0, top: 100, mode: 'full', game_ids: 1,
        }, 0));
        assert.equal(auth.snapshot().count, 0);
        // Corrupted persisted auth401 files must fail-closed on load
        const corruptFile = path.join(authDir, `bad_${i % 16}.json`);
        const uid = rng.uuid();
        const corruptPayload = rng.pick([
          '{broken', '{}', JSON.stringify({version: 1, stopped: false, pauseUntil: 0, last: null, events: [[uid, t, 'GetLiveInitData', t + 15]]}),
          JSON.stringify({version: 1, stopped: false, pauseUntil: 0, last: 'not-obj', events: []}),
          JSON.stringify({version: 1, stopped: false, pauseUntil: 0, last: {at: t, operation: 'GetLiveInitData', endpoint: INIT_API, category: null, skip: null, top: null, mode: null, game_ids: 0},
            events: [[uid.toLowerCase(), t, 'GetLiveInitData', t + 15], [uid.toUpperCase(), t, 'GetLiveInitData', t + 15]]}),
          JSON.stringify({version: 1, stopped: false, pauseUntil: 0, last: {at: t, operation: 'GetLiveInitData', endpoint: INIT_API, category: null, skip: null, top: null, mode: null, game_ids: 0},
            events: [[[uid], t, 'GetLiveInitData', t + 15]]}),
        ]);
        fs.writeFileSync(corruptFile, corruptPayload, {mode: 0o600});
        assert.throws(() => new SynottipAuth401(corruptFile, () => t), `corrupt auth401 file must fail closed`);
        // Terminal 403/407/429/302/HTML-200/truncated-HTML & binary/truncated JSON on TiposCollector
        const term = rng.pick([403, 407, 429, 'redirect', 'challenge', 'html200', 'trunc_html', 'binary_200', 'trunc_json']);
        const col = new TiposCollector({
          site: SITES.synottip, networkPaced: true, auth401: auth, now: () => t, sleep: async ms => { t += ms / 1000; },
          cfg: {}, load: () => ({}), save: () => {}, plan: () => ({}), upload: async () => {},
          evalAsync: async () => JSON.stringify(
            term === 'html200' ? {s: 200, t: '<!doctype html><html><body>Challenge</body></html>'}
            : term === 'trunc_html' ? {s: 200, t: '  <html><head><title>Verify'}
            : term === 'binary_200' ? {s: 200, t: '\x00\xff\xfe\x01binary\x00garbage'}
            : term === 'trunc_json' ? {s: 200, t: '{"Result":1,"ReturnValue":"CgA'}
            : {s: term, retry: term === 429 ? '1800' : null}
          ),
        });
        await col._issue('GetWebStandardEvents', {CategoryID: '28'}, 'discovery', false);
        assert.equal(auth.snapshot().count, 0, `${term} must not increment 401 counter`);
        if (term === 'binary_200' || term === 'trunc_json') {
          assert.equal(col.blocked(), false, `${term} malformed body must fail closed without false terminal auth block`);
        } else {
          assert.equal(col.blocked(), true, `${term} must block immediately`);
        }
        checks++;
      }
    } catch (err) {
      failures.push({track: 'synottip_document_and_auth401', timeline: i, mode, error: err.message});
    }
  }
  return {timelines: count, checks};
}

// --------------------------------------------------------------------------- Track 4: Queue 413 Split, Pool, Plan Gate, Budget

async function runTrack4QueuePoolPlan(count, rng, failures, tmpRoot) {
  let checks = 0;
  const denialDir = path.join(tmpRoot, 'denials');
  fs.mkdirSync(denialDir, {recursive: true});

  for (let i = 0; i < count; i++) {
    const mode = i % 5;
    try {
      if (mode === 0) {
        // queue.mjs HTTP 413 recursive/iterative split including single oversized item, mixed 413+5xx, null api, size<=0
        const batchSize = rng.pick([0, -1, 1, 2, 3, 5, 8, 13, 30]);
        const nItems = rng.int(1, 18);
        const items = Array.from({length: nItems}, (_, k) => ({
          id: k,
          big: rng.bool(0.3),
          payload: 'x'.repeat(rng.int(10, 120)),
        }));
        const delivered = [];
        let seenInFlush = new Set();
        let apiViolation = null;
        let apiCalls = 0;
        const injectNullReply = rng.bool(0.15);
        const injectMid500 = rng.bool(0.25);
        let didMidFail = false;

        const q = createQueue({
          api: async (_url, init) => {
            apiCalls++;
            if (apiCalls > 200) {
              apiViolation = `queue413#${i}: runaway recursion/loop (${apiCalls} calls)`;
              return {ok: true, status: 200};
            }
            const batch = JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items;
            const sig = batch.map(x => x.id).join(',');
            if (injectNullReply && apiCalls === 1) return null;
            if (batch.some(x => x.big)) {
              if (seenInFlush.has(sig)) apiViolation = `queue413#${i}: resent already-413 batch [${sig}] within same flush`;
              seenInFlush.add(sig);
              return {ok: false, status: 413};
            }
            if (injectMid500 && !didMidFail && apiCalls >= 2) {
              didMidFail = true;
              return {ok: false, status: 503};
            }
            delivered.push(...batch.map(x => x.id));
            return {ok: true, status: 200, json: async () => ({ok: true, accepted: batch.length, rejected_indices: []})};
          },
          now: () => 1000, keep: 100, size: batchSize, bytes: 1024 * 1024,
        });
        for (const it of items) q.up.queue.push(it);
        let flushes = 0;
        while (q.up.queue.length && flushes++ < 40) {
          seenInFlush = new Set();
          await q.flush();
          if (apiViolation) throw new Error(apiViolation);
        }
        assert.equal(q.up.busy, false);
        assert.equal(q.up.queue.length, 0, `queue413#${i}: queue did not drain`);
        assert.equal(q.up.bytes, 0, `queue413#${i}: leaked up.bytes=${q.up.bytes}`);
        const expectedOk = items.filter(x => !x.big).map(x => x.id).sort((a, b) => a - b);
        const expectedDrop = items.filter(x => x.big).length;
        assert.deepEqual(delivered.sort((a, b) => a - b), expectedOk, `queue413#${i}: valid items lost or duplicated`);
        assert.equal(q.up.dropped, expectedDrop, `queue413#${i}: dropped count mismatch`);
        checks++;
      } else if (mode === 1) {
        // queue.mjs adversarial items (non-object, circular, huge) & receipt() with partial rejection
        const q = createQueue({
          api: async (_url, init) => {
            const batch = JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items;
            return {ok: true, status: 200, json: async () => ({ok: true, accepted: batch.length - 1, rejected_indices: [0]})};
          },
          now: () => 2000, keep: 5, size: 4, bytes: 2048,
        });
        // Non-object & unserializable items must not throw or corrupt up.bytes
        const circ = {}; circ.self = circ;
        q.up.queue.push(null, undefined, 123, 'str', circ, {ok: 1});
        assert.ok(q.up.bytes >= 0, `queue_bad_items#${i}: negative bytes`);
        await q.flush();
        assert.equal(q.up.bytes, 0);
        // receipt() with 2 items, index 0 rejected, index 1 accepted
        const q2 = createQueue({
          api: async (_url, init) => {
            const batch = JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items;
            if (batch.length > 1) return {ok: false, status: 413};
            return batch[0].bad
              ? {ok: true, status: 200, json: async () => ({ok: true, accepted: 0, rejected_indices: [0]})}
              : {ok: true, status: 200, json: async () => ({ok: true, accepted: 1, rejected_indices: []})};
          },
          now: () => 2000, keep: 10, size: 10,
        });
        const p1 = q2.receipt({bad: true});
        const p2 = q2.receipt({bad: false});
        let drain = 0;
        while ((q2.up.queue.length || q2.up.busy) && drain++ < 20) {
          await new Promise(r => setImmediate(r));
          await q2.flush();
        }
        assert.deepEqual(await Promise.all([p1, p2]), [false, true]);
        checks++;
      } else if (mode === 2) {
        // pool.mjs chaos: workers, dedup, cancel, stop, deadlines, NaN priority
        let t = 5000, active = 0, peak = 0;
        const maxWorkers = rng.int(1, 5);
        const pool = createWorkerPool({
          maxWorkers,
          maxQueue: rng.pick([4, 16, NaN]),
          now: () => t,
          pace: async () => { await Promise.resolve(); return !rng.bool(0.1); },
        });
        const order = [];
        const jobs = [];
        // Queue a NaN priority job and a priority-1 job while worker is busy
        let releaseFirst;
        const holdP0 = new Promise(r => { releaseFirst = () => r('held'); });
        const hold = pool.submit('hold', () => holdP0, {priority: 1});
        jobs.push(hold.promise.catch(() => 'err'));
        // Fill remaining worker slots if maxWorkers > 1
        const holds = [];
        for (let w = 1; w < maxWorkers; w++) {
          let rel;
          const hp = new Promise(r => { rel = () => r('h'); });
          const s = pool.submit('hold_' + w, () => hp, {priority: 1});
          holds.push(rel);
          jobs.push(s.promise.catch(() => 'err'));
        }
        const nanJob = pool.submit('nan_prio', async () => { order.push('nan'); return 'nan'; }, {priority: NaN});
        const hiJob = pool.submit('hi_prio', async () => { order.push('hi'); return 'hi'; }, {priority: 1});
        jobs.push(nanJob.promise.catch(() => 'err'), hiJob.promise.catch(() => 'err'));
        releaseFirst();
        for (const r of holds) r();
        await Promise.all(jobs);
        if (order.includes('hi') && order.includes('nan')) {
          assert.equal(order.indexOf('hi') < order.indexOf('nan'), true,
            `pool#${i}: NaN priority preempted priority 1! order=${order.join(',')}`);
        }
        // Now burst random jobs with cancel/deadline/errors
        const burst = [];
        for (let k = 0; k < 12; k++) {
          const key = `k_${rng.int(0, 7)}`;
          const sub = pool.submit(key, async () => {
            active++; peak = Math.max(peak, active);
            await Promise.resolve();
            active--;
            if (rng.bool(0.2)) throw new Error('deadline_user_err');
            return k;
          }, {priority: rng.int(1, 50), deadline: rng.bool(0.2) ? t - 1 : t + 100});
          burst.push(sub.promise.catch(() => null));
          if (rng.bool(0.2)) pool.cancel(key);
        }
        if (rng.bool(0.3)) pool.stop();
        await Promise.all(burst);
        assert.ok(peak <= maxWorkers, `pool#${i}: peak ${peak} > maxWorkers ${maxWorkers}`);
        const st = pool.status();
        assert.equal(st.active_workers, 0);
        assert.equal(st.inflight, 0);
        pool.stop();
        checks++;
      } else if (mode === 3) {
        // plan.mjs: backward clock jump fail-closed + denial store corruption + verify poller null items
        let t = 50000;
        const gate = createPlanGate({now: () => t, ttl: 30, requirePlan: true});
        assert.equal(gate.apply({at: t, disabled: []}), true);
        assert.equal(gate.off('nike'), false);
        // Clock jumps BACKWARD by 60s -> old plan.at is now in the future -> MUST fail closed AND accept fresh plan with new ban!
        t -= 60;
        assert.equal(gate.valid(), false, `planGate#${i}: future plan after backward clock jump must be invalid (fail-closed)`);
        assert.equal(gate.off('nike'), true, `planGate#${i}: must fail-closed after backward clock jump`);
        assert.equal(gate.apply({at: t, disabled: ['nike']}), true, `planGate#${i}: fresh plan after backward jump must be accepted`);
        assert.equal(gate.off('nike'), true, `planGate#${i}: new ban must take effect`);
        assert.equal(gate.off('stake'), false);

        // Corrupted denial store file: null/primitive site entries must NOT crash unsent/confirm/settle and must fail-closed
        const dfile = path.join(denialDir, `d_${i % 32}.json`);
        fs.writeFileSync(dfile, JSON.stringify({nike: null, stake: 'corrupt', tipsport: {status: '403', at: t}}));
        const ds = createDenialStore({file: dfile, now: () => t});
        assert.ok(Array.isArray(ds.unsent()));
        assert.equal(ds.has('tipsport'), true);
        ds.confirm('stake');
        ds.settle(t + 10);

        // createVerifyPoller with null/primitive elements in by_site[site] must not crash
        let verified = 0;
        const poller = createVerifyPoller({
          site: 'nike', now: () => t,
          onVerify: async () => { verified++; return true; },
          api: async url => url === '/api/ingest-verify'
            ? {ok: true, text: async () => JSON.stringify({by_site: {nike: [null, 'bad', 123, {request_id: 'r1', fixture_id: '1', deadline_at: t + 10}]}})}
            : {ok: true, text: async () => '{"ok":true}'},
        });
        const pr = await poller.pollOnce();
        assert.equal(pr.handled, 1, `verifyPoller#${i}: valid item after null skipped/crashed`);
        assert.equal(verified, 1);
        assert.equal(looksHtml('  <!DOCTYPE html><html>'), true);
        assert.equal(looksHtml('{"ok":true}'), false);
        assert.equal(markerSite('https://www.nike.sk/__surebet_blocked'), 'nike');
        assert.equal(markerSite('https://www.tipsport.sk/__surebet_blocked', 'chance'), 'chance');
        assert.equal(markerSite('https://example.com'), null);
        assert.equal(receiverBlocks({finished: [null, {state: 'blocked', tab: 't1', age: 10}, {state: 'blocked', tab: 't2', age: NaN}, {state: 'ok', tab: 't3', age: 5}]}, t, {}).length, 1);
        assert.equal(receiverBlocks({finished: [{state: 'blocked', tab: 't1', age: 10}]}, t, {t1: t - 10}).length, 0);
        checks++;
      } else {
        // browser-budget.mjs + ResourceLedger + TransportTimer
        assert.equal(centralBlocked(null, 'nike'), true, 'null central must fail-closed');
        assert.equal(centralBlocked(undefined, 'nike'), true, 'undefined central must fail-closed');
        const crc = centralRateCfg({nike: {effective_ceiling_rps: 10, initial_rps: 2}}, 'nike', {});
        assert.equal(crc.nike_hard_max_rps, 10);
        assert.equal(crc.nike_initial_rps, 2);
        let permitT = 1000;
        const permitRate = new AdaptiveRate({now: () => permitT, sleep: async ms => { permitT += ms / 1000; }, load: () => ({}), save: () => {}, cfg: {nike_initial_rps: 2, nike_hard_max_rps: 4}}, 'nike', 2, 1, 4);
        const permitCol = {adaptive: permitRate, blocked: () => false, admitted: 0};
        const permit = createBudgetPermit({col: permitCol, lost: () => false});
        assert.equal(await permit(), true);
        assert.equal(permitCol.admitted, 1);
        assert.equal(admitType(null, 'F1'), false);
        assert.equal(admitType({resourceType: 'Script', frameId: 'F1'}, 'F1'), false);
        assert.equal(admitType({resourceType: 'WebSocket', frameId: 'F1'}, 'F1'), false);
        assert.equal(admitType({resourceType: 'Document', frameId: 'F2'}, 'F1'), false);
        assert.equal(admitType({resourceType: 'Document', frameId: 'F1'}, 'F1'), true);
        assert.equal(admitType({resourceType: 'Fetch', frameId: 'F2'}, 'F1'), true);

        let t = 1000;
        const holder = {};
        const col = {admitted: 10, stat: {requests: 8}};
        feedBackground(holder, col, () => t);
        t += 5; col.admitted = 20; col.stat.requests = 16;
        feedBackground(holder, col, () => t);
        assert.ok(Number.isFinite(col.actualRps) && col.actualRps >= 0);
        // Backward clock jump in feedBackground
        t -= 10; col.admitted = 25;
        feedBackground(holder, col, () => t);
        assert.ok(Number.isFinite(col.actualRps) && col.actualRps >= 0);

        // ResourceLedger mixed-case CF-Mitigated challenge must fail-closed
        const rl = new ResourceLedger();
        rl.checkMainDocument(200, {'CF-Mitigated': rng.pick(['challenge', 'Challenge', ' CHALLENGE '])});
        assert.ok(rl.incomplete && rl.incomplete.includes('challenge'), `ResourceLedger missed case-insensitive challenge`);

        // TransportTimer under adversarial timings
        const tt = new TransportTimer();
        let measured = 0;
        tt.onMeasurement = (q, l) => {
          assert.ok(Number.isFinite(q) && q >= 0 && Number.isFinite(l) && l >= 0);
          measured++;
        };
        tt.onRequest({requestId: 'r1', type: 'Fetch', timestamp: 100, request: {url: 'https://x.test/a'}}, null);
        tt.onResponse({requestId: 'r1', response: {status: 200, timing: {requestTime: 101, sendStart: 0, receiveHeadersEnd: rng.pick([50, -1, NaN, Infinity])}}}, null);
        tt.onRequest({requestId: 'r2', type: 'XHR', timestamp: NaN, request: {url: 'https://x.test/b'}}, null);
        tt.onResponse({requestId: 'r2', response: {status: 200, timing: {requestTime: 101, sendStart: 0, receiveHeadersEnd: 10}}}, null);
        assert.ok(measured <= 1);
        checks++;
      }
    } catch (err) {
      failures.push({track: 'queue_flush_413_and_pool', timeline: i, mode, error: err.message});
    }
  }
  return {timelines: count, checks};
}

// --------------------------------------------------------------------------- Track 5: Bookmaker Parsers, Helpers & Collector Loops

async function runTrack5ParsersAndLoops(count, rng, failures) {
  let checks = 0;
  const badShapes = [null, undefined, 0, 123, 'str', true, {}, [], [null], [123], {a: null}];

  for (let i = 0; i < count; i++) {
    const mode = i % 7;
    try {
      if (mode === 0) {
        // tipos.mjs protobuf parsers: truncated varints, overlong 0x80*160 varints (NaN!), truncated len/fixed32/fixed64, random bytes
        const overlongLen = Buffer.concat([Buffer.from([0x0a]), Buffer.alloc(160, 0x80), Buffer.from([0x01])]);
        assert.equal(eventCount(overlongLen), -1, 'eventCount must reject overlong NaN varint');
        assert.equal(pageEvents(overlongLen), -1, 'pageEvents must reject overlong NaN varint');
        assert.equal(detailContents(overlongLen.toString('base64')), null, 'detailContents must reject overlong varint');

        const truncField3 = Buffer.from([0x18, 0x80]); // field 3 truncated varint
        assert.equal(eventCount(truncField3), -1, 'eventCount must reject truncated field-3 varint');

        const truncLen = Buffer.from([0x0a, 0x64, 0x01]); // field 1 len=100, only 1 byte follows
        assert.equal(eventCount(truncLen), -1, 'eventCount must reject truncated length-delimited field');
        assert.equal(pageEvents(truncLen), -1, 'pageEvents must reject truncated length-delimited field');

        const truncFixed32 = Buffer.from([0x0d, 0x01, 0x02]); // wire 5 truncated (only 2 bytes)
        assert.equal(eventCount(truncFixed32), -1, 'eventCount must reject truncated fixed32');
        assert.equal(pageEvents(truncFixed32), -1, 'pageEvents must reject truncated fixed32');

        const truncFixed64 = Buffer.from([0x09, 0x01, 0x02, 0x03]); // wire 1 truncated
        assert.equal(eventCount(truncFixed64), -1, 'eventCount must reject truncated fixed64');
        assert.equal(pageEvents(truncFixed64), -1, 'pageEvents must reject truncated fixed64');

        // Random binary protobuf fuzz
        const len = rng.int(1, 64);
        const raw = Buffer.alloc(len);
        for (let b = 0; b < len; b++) raw[b] = rng.int(0, 255);
        const b64 = raw.toString('base64');
        const ec = eventCount(b64);
        assert.ok(typeof ec === 'number' && (ec === -1 || (Number.isFinite(ec) && ec >= 0)), `bad eventCount: ${ec}`);
        const pe = pageEvents(b64);
        assert.ok(Number.isInteger(pe) && pe >= -1, `bad pageEvents: ${pe}`);
        assert.ok(Array.isArray(pageGames(b64)));
        assert.ok(Array.isArray(catalogueSports(b64)));
        assert.ok(Array.isArray(availableGames(b64)));
        const dc = detailContents(b64);
        assert.ok(dc === null || (typeof dc === 'object' && Number.isSafeInteger(dc.eventId)));
        // Non-string inputs must never crash
        for (const bad of [null, undefined, 123, {}]) {
          assert.equal(eventCount(bad), -1);
          assert.equal(pageEvents(bad), -1);
          assert.equal(detailContents(bad), null);
          assert.deepEqual(catalogueSports(bad), []);
          assert.deepEqual(availableGames(bad), []);
          assert.equal(tokenOf(bad), null);
          assert.equal(isOurs(bad), false);
        }
        checks++;
      } else if (mode === 1) {
        // nike.mjs trimNike, menuSlugs, days, rows/nextPriority with mixed row lengths & adversarial payloads
        for (const bad of [
          null, undefined, {},
          {markets: [null, {marketId: 1, name: 123}, {marketId: 2, name: {}}, {marketId: 3, name: 'Zápas'}], sportEvents: {}, bets: 'bad'},
          {markets: [{marketId: '1', name: 'Zápas'}], sportEvents: [null, {sportEventId: 1}], bets: [null, {marketId: '1', betId: 'b1'}]},
        ]) {
          const out = trimNike(bad);
          if (bad && Array.isArray(bad.markets)) {
            assert.ok(Array.isArray(out.sportEvents) && Array.isArray(out.markets) && Array.isArray(out.bets));
          }
        }
        for (const bad of badShapes) {
          assert.ok(Array.isArray(menuSlugs(bad)));
        }
        assert.ok(Array.isArray(nikeDays(NaN, NaN)));
        // Mixed-length detail rows must not produce NaN in nextPriority
        let t = 50000;
        const nc = new NikeCollector({
          now: () => t, sleep: async ms => { t += ms / 1000; }, upload: async () => true,
          plan: () => ({at: t, detail: {nike: [
            ['101', t - 10, 1, t + 3600, 3, t - 200, 0, 0, 5],
            ['102', t - 10, 1], // short row mixed with long row!
            null,
            ['103', NaN, 1],
          ]}}),
          say: () => {}, cfg: {nike_rps: 2}, load: () => ({}), save: () => {},
          evalAsync: async () => ({s: 200, t: '{}'}),
        });
        const rows = nc.rows();
        const choice = nc.nextPriority(rows, t, new Set());
        assert.ok(choice === null || Array.isArray(choice));
        checks++;
      } else if (mode === 2) {
        // fortuna.mjs trimFortuna & matches() with adversarial payloads + doxx.mjs trimDoxx
        const advOverview = {fix1: 'not-array', fix2: 123, fix3: {}, fix4: null, fix5: [null, {marketTypeName: 456}, {name: {}}, {marketTypeName: 'Výsledok zápasu'}]};
        const trimmedOv = trimFortuna('/markets/api/v1_0/fixtures/markets/overview?fixtureIds=1', advOverview);
        assert.equal(trimmedOv.fix5.length, 1);
        assert.deepEqual(trimmedOv.fix1, []);
        const trimmedDet = trimFortuna('/markets/api/v1_0/fixture/1/markets', [null, {marketTypeName: 999}, {name: 'Počet gólov'}]);
        assert.equal(trimmedDet.length, 1);

        let t = 10000;
        const fc = new FortunaCollector({
          now: () => t, sleep: async ms => { t += ms / 1000; }, upload: async () => true,
          plan: () => ({at: t, wanted: {fortuna: []}}), say: () => {}, cfg: {fortuna_rps: 5},
          load: () => ({}), save: () => {},
          evalAsync: async () => JSON.stringify({s: 200, t: JSON.stringify({
            fixtures: [null, undefined, {kind: 'PREMATCH', id: 1, startDatetime: (t + 3600) * 1000}],
            pagingInfo: {hasNext: false},
          })}),
        });
        await fc.matches();
        assert.ok(fc.fx.length >= 1, 'Fortuna matches must survive null fixture elements');
        for (const bad of badShapes) trimDoxx(bad);
        checks++;
      } else if (mode === 3) {
        // tipsport-cells.mjs, tipsport-plan.mjs, tipsport-verify.mjs under corrupted shapes
        const evilList = {
          offerSuperSports: rng.pick([
            'bad', 123, {}, [null, {id: {superSportId: 16}, tabs: 'not-array'}],
            [{id: 16, name: 'Fotbal', matchesTotalCount: 1, tabs: [null, {
              matchView: 'MATCH', subTabs: {},
              offerCompetitionAnnuals: [null, {name: 'Liga', matches: [null, {
                id: 500, nameFull: 'A - B', inLive: false, dateClosed: '2099-01-01T12:00:00+01:00',
                oppRows: rng.pick([{}, 123, [null, {oppsTab: {}}], [{oppsTab: [null, {id: 10, eventId: 20, odd: 2.1, bettingEnabled: true}]}]]),
              }]}],
            }]}],
          ]),
          pagination: rng.pick([null, 'bad', {nextPage: 'yes', page: NaN}]),
        };
        const ls = listScan(evilList);
        assert.ok(Array.isArray(ls.matches));
        const cm = countMatches(evilList);
        assert.ok(Number.isInteger(cm) && cm >= 0);

        const evilDetail = {
          match: rng.pick([
            null, 123,
            {id: 500, eventTables: 'not-array', eventTableGroups: {}},
            {id: 500, eventTables: [null, {id: 1, boxes: 'bad'}, {id: 2, boxes: [null, {cells: 'bad'}, {cells: [null, {id: 1, eventId: 2, odd: 1.9, active: true}]}]}],
              eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: [1, 2]}]},
          ]),
        };
        const ds = detailScan(evilDetail);
        if (ds) {
          const conf = scanForConfirmation(ds, 'detail', '500', ['1'], ['2'], 10000);
          assert.ok(conf && conf.selections instanceof Map);
          // Bad shape MUST NOT produce authoritativeAbsence!
          assert.equal(detailCompleteness(evilDetail.match).complete, false);
        }
        // parseStart adversarial inputs
        for (const badDate of ['', null, undefined, '2026-99-99T99:99:99', '2026-02-31T25:61:00', 'not-a-date']) {
          const ps = parseStart(badDate);
          assert.equal(ps, null, `parseStart(${JSON.stringify(badDate)}) should be null, got ${ps}`);
        }
        assert.ok(Number.isFinite(parseStart('2026-12-15T18:00:00+01:00')));
        assert.ok(Number.isFinite(parseStart('2026-06-15T18:00:00')));
        checks++;
      } else if (mode === 4) {
        // TipsportCollector + VerifyRegistry + planNext scheduling under adversarial verify/429/401/302
        let t = 50000;
        const reg = new VerifyRegistry();
        reg.sync([null, {}, {request_id: 'r1', fixture_id: '123', deadline_at: t + 10, market_ids: ['10'], selection_ids: ['20']},
          {request_id: 'r2', fixture_id: '123', deadline_at: t + 10, market_ids: ['bad']}], t);
        assert.equal(reg.size, 1, 'VerifyRegistry must reject corrupted target IDs');

        const mb = new MatchBook(), vb = new ViewBook();
        vb.declare('MATCH', [16], t);
        mb.observe('123', {start: t + 1800, sportId: 16}, t);
        const plan = {at: t, wanted: {tipsport: ['123', 'toString', 'constructor']}, hot: {tipsport: ['123']},
          overlap: {tipsport: {stale: false, fixtures: {'123': {bookmaker_count: 2, identity_provenance: 'verified_anchor', multiplier: 0.7}}}}};
        const next = planNext({now: t, matches: mb, views: vb, discovery: {complete: true, finishedAt: t}, plan});
        assert.ok(Array.isArray(next.detailJobs));
        const picked = pickDetail(next.detailJobs, [], next.shares);
        assert.ok(picked === null || typeof picked.id === 'string');
        assert.ok(pickLane({verify: false, discovery: false, view: true, detail: true}, []) !== null);

        // overlap.mjs null snap & NaN priorityScore + tipsport-gateway.mjs + parseVerifyRow + looksSrl
        assert.equal(overlapTier(null, '123'), 'unmatched');
        assert.equal(overlapFactor(null, '123'), 1);
        assert.equal(overlapSnapshot(plan, 'tipsport')?.stale, false);
        const ps = priorityScore(null, '123', {ageSec: NaN, targetSec: NaN, startInSec: NaN});
        assert.ok(Number.isFinite(ps) && ps >= 0, `priorityScore returned non-finite: ${ps}`);
        assert.equal(parseVerifyRow(null), null);
        assert.equal(looksSrl('Team A SRL - Team B'), true);
        assert.equal(looksSrl(null, 'Arsenal - Chelsea'), false);
        // tipsport-gateway.mjs fail-closed route & verification checks
        assert.throws(() => assertTipsportRoute(null, '/tmp/proxies.json'));
        assert.throws(() => assertTipsportRoute({bookmaker: 'tipsport', enabled: false, source: 'proxies.json', effectiveRoute: 'direct'}, '/tmp/proxies.json'));
        assert.throws(() => assertTipsportRoute({bookmaker: 'tipsport', enabled: true, source: 'proxies.json', username: 'u'}, '/tmp/proxies.json'));
        assert.doesNotThrow(() => assertTipsportRoute({bookmaker: 'tipsport', enabled: true, source: 'proxies.json'}, '/tmp/proxies.json'));
        const gv = gatewayVerification(async () => rng.pick([null, {ok: false}, {ok: true, json: async () => null}, {ok: true, json: async () => ({ok: true, accepted: 1, rejected: {}})}]));
        const gvRes = await gv.uploadVerified({id: 1});
        assert.equal(typeof gvRes, 'boolean');
        assert.equal(typeof tipsportRetries(2, 100, 'stopped', true, {stat: {ok: 1}, blockedUntil: 0, d: {now: () => t}}), 'number');
        checks++;
      } else if (mode === 5) {
        // stake.mjs & stake-lifecycle.mjs: malformed fixtures, concurrent 429/403, CAS claimer/acceptOddsCapture
        assert.ok(trimFixture(null) && trimFixture(null).id === null);
        assert.ok(trimFixture(undefined) && trimFixture(undefined).id === null);
        assert.equal(validRow(null), false);
        assert.equal(validRow({id: 'a|b', slug: 'ok-slug', data: {__typename: 'SportFixtureDataMatch'}}), false);

        let t = 60000;
        const uploaded = [];
        const sc = new StakeCollector({
          now: () => t, sleep: async ms => { t += ms / 1000; }, upload: async x => uploaded.push(x),
          plan: () => ({at: t, disabled: []}), say: () => {}, cfg: {stake_rps: 2},
          load: () => ({}), save: () => {},
          evalAsync: async () => JSON.stringify({s: 200, t: JSON.stringify({data: {slugTournament: {fixtureList: [
            {id: 'fx1', slug: 'a-vs-b', status: 'active', data: {__typename: 'SportFixtureDataMatch', startTime: new Date((t + 3600) * 1000).toISOString()},
              group: rng.pick([null, {}, 'bad', [null, {templates: 'bad'}, {templates: [null, {extId: 1, markets: 'bad'}]}]])},
          ]}}})}),
        });
        sc.tours.set('soccer|uk/epl', {sport: 'soccer', category: 'uk', tournament: 'epl', passAt: 0, pagesDone: 0});
        const passOk = await sc.pass('soccer|uk/epl');
        assert.equal(passOk, true, 'Stake pass must not crash on malformed fixture.group');

        // Concurrent 429 (3600s) then 403 (0s) must NOT shorten blockedUntil or double-cut rate!
        const resolvers = [];
        const sc2 = new StakeCollector({
          now: () => t, sleep: async ms => { t += ms / 1000; }, upload: async x => uploaded.push(x),
          plan: () => ({at: t, disabled: []}), say: () => {}, cfg: {stake_rps: 2},
          load: () => ({}), save: () => {},
          evalAsync: () => new Promise(res => resolvers.push(x => res(JSON.stringify(x)))),
        });
        const rate0 = sc2.rate;
        const g1 = sc2.gql(Q_DETAIL, {f: 'a'}, 'refresh');
        const g2 = sc2.gql(Q_DETAIL, {f: 'b'}, 'refresh');
        await new Promise(r => setImmediate(r));
        resolvers[0]({s: 429, retry: '3600'});
        await g1;
        const until1 = sc2.blockedUntil, rate1 = sc2.rate;
        assert.ok(until1 >= t + 3600);
        assert.ok(rate1 < rate0);
        resolvers[1]({s: 403, retry: null});
        await g2;
        assert.ok(sc2.blockedUntil >= until1, `Stake concurrent 403 shortened blockedUntil: ${sc2.blockedUntil} < ${until1}`);
        assert.equal(sc2.rate, rate1, `Stake concurrent 403 double-cut rate: ${sc2.rate} !== ${rate1}`);

        // acceptOddsCapture stale generation / lease identity + bindGeneration + createEpisodeClaimer
        const leaseA = {serverGen: 5}, leaseB = {serverGen: 5};
        const item = {url: 'https://stake.com/_api/v1/graphql', captured_at: t};
        assert.equal(isStakeOddsItem(item), true);
        assert.equal(bindGeneration(item, 5), true);
        assert.equal(bindGeneration(item, 6), false, 'bindGeneration must never re-tag an already-bound item');
        assert.equal(acceptOddsCapture(item, {capturedLease: leaseA, currentLease: leaseB, phase: 'running', currentGen: 5}).ok, false);
        assert.equal(acceptOddsCapture(item, {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: 6}).ok, false);
        assert.equal(acceptOddsCapture(item, {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: 5}).ok, true);
        assert.equal(isStaleGeneration(item, 6), true);
        assert.equal(isStaleGeneration(item, 5), false);
        // createEpisodeClaimer fail-closed on malformed record
        let epRec = {kind: 'corrupt_unknown'};
        const claimer = createEpisodeClaimer({
          casPost: async (prev) => ({generation: prev + 1, advanced: true}),
          randomToken: () => 'tok_12345678',
          planned: () => 5,
          readRecord: () => epRec,
          writeRecord: async r => { epRec = r; },
          now: () => t,
        });
        await assert.rejects(() => claimer.claimEpisode());
        epRec = null;
        const granted = await claimer.claimEpisode();
        assert.equal(granted.generation, 6);
        checks++;
      } else {
        // core.mjs StandalonePlanner adversarial list_hints & state load
        let t = 80000;
        const sp = new StandalonePlanner(() => ({
          at: t,
          bet365: {
            enabled: true, version: 2,
            list_hints: {E100: null, E101: 'bad', E102: {paired: 1, hot: 0, alone: 0}},
            targets: [null, {event_id: '123', start: t + 3600, markets: ['h2h'], priority: 1}],
          },
        }), () => t, {sports: ['soccer']});
        sp.catalogAt = t;
        sp.leagues.set('E100', {lid: 'E100', name: 'L', region: 'R', state: 'ok', next: t + 3600, visited: 0, n: 5, hold: 0});
        sp.load({v: 1, mode: 1, leagues: [null, {lid: 'E102', state: 'ok', next: t + 3600}], fixtures: [null], regions: [null], visited: [null]});
        const job = sp.next('lists');
        assert.ok(job === null || typeof job === 'object');
        assert.equal(listKey('not-a-url'), null);
        assert.equal(matchesRoute('%E0%A4%A', 'https://www.bet365.com/#'), false);
        checks++;
      }
    } catch (err) {
      failures.push({track: 'bookmaker_parsers_and_loops', timeline: i, mode, error: err.message});
    }
  }
  return {timelines: count, checks};
}

// --------------------------------------------------------------------------- Main Runner

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const t0 = performance.now();
  const rng = makeRng(opts.seed);
  const failures = [];

  // Proportional allocation across the 5 tracks (sums to exactly opts.timelines)
  const w1 = Math.round(opts.timelines * 0.22);
  const w2 = Math.round(opts.timelines * 0.20);
  const w3 = Math.round(opts.timelines * 0.18);
  const w4 = Math.round(opts.timelines * 0.15);
  const w5 = Math.max(1, opts.timelines - (w1 + w2 + w3 + w4));

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'sb-node-chaos-'));
  let results;
  const timed = async fn => {
    const s = performance.now();
    const out = await fn();
    return {...out, duration_ms: Math.round(performance.now() - s)};
  };
  try {
    results = {
      adaptive_rate_mixed_classes: await timed(() => runTrack1MixedClasses(w1, rng, failures)),
      adaptive_rate_overload_and_edges: await timed(() => runTrack2OverloadAndEdges(w2, rng, failures)),
      synottip_document_and_auth401: await timed(() => runTrack3SynottipGuards(w3, rng, failures, tmpRoot)),
      queue_flush_413_and_pool: await timed(() => runTrack4QueuePoolPlan(w4, rng, failures, tmpRoot)),
      bookmaker_parsers_and_loops: await timed(() => runTrack5ParsersAndLoops(w5, rng, failures)),
    };
  } finally {
    fs.rmSync(tmpRoot, {recursive: true, force: true});
  }

  const durationMs = Math.round(performance.now() - t0);
  const totalTimelines = Object.values(results).reduce((a, r) => a + r.timelines, 0);
  const totalChecks = Object.values(results).reduce((a, r) => a + r.checks, 0);
  const summary = {
    seed: opts.seed,
    fast: opts.fast,
    total_timelines: totalTimelines,
    total_checks: totalChecks,
    duration_ms: durationMs,
    failures_count: failures.length,
    tracks: results,
    sample_failures: failures.slice(0, 25),
  };

  if (opts.jsonOut) {
    fs.mkdirSync(path.dirname(path.resolve(opts.jsonOut)), {recursive: true});
    fs.writeFileSync(opts.jsonOut, JSON.stringify(summary, null, 2) + '\n');
  }

  console.log(`chaos_adaptive_rate: seed=${opts.seed} timelines=${totalTimelines} checks=${totalChecks} duration=${durationMs}ms failures=${failures.length}`);
  for (const [name, r] of Object.entries(results)) {
    const fCount = failures.filter(f => f.track === name).length;
    console.log(`  - ${name}: timelines=${r.timelines} checks=${r.checks} duration=${r.duration_ms}ms failures=${fCount}`);
  }
  if (failures.length) {
    const seen = new Set();
    console.error('\nUnique failure signatures:');
    for (const f of failures) {
      const sig = `${f.track}[mode=${f.mode}]: ${f.error.replace(/#\d+/g, '#N').replace(/\d+\.\d+/g, 'X')}`;
      if (seen.has(sig)) continue;
      seen.add(sig);
      console.error(`  * ${f.track} (timeline=${f.timeline}, mode=${f.mode}): ${f.error}`);
      if (seen.size >= 30) break;
    }
    process.exit(1);
  }
}

await main();
