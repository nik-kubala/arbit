// Offline: node test-tipsport-r39.mjs [R38/tipsport-plan.mjs]. Nie meranie produkcie.
// Rovnaká obsluha v oboch behoch: 1 pracovník, 1116 slotov / 1680 s, 27 discovery,
// 277 pohľadov, najviac 812 detailov. Pevné časy štartu, počas behu lead klesá.
// Najbližší štart je v 1800 s: nikto počas 1680 s nevypadne z pôvodnej kohorty.
import assert from 'node:assert/strict';
import {resolve} from 'node:path';
import {TipsportCollector} from './tipsport.mjs';
import * as current from './tipsport-plan.mjs';

const base = 1800000000, duration = 1680, slots = 1116, step = duration / slots, ttl = 300;
const availability = Array(slots).fill('detail');
for (let i = 1; i <= 27; i++) availability[Math.round(i * 60 / step)] = 'discovery';
const free = availability.flatMap((lane, i) => lane === 'detail' ? [i] : []);
for (let i = 0; i < 277; i++) availability[free[Math.floor((i + 0.5) * free.length / 277)]] = 'view';

// Syntetická koncentrácia ponuky a vekov, nie rekonštrukcia obsahu odpovedí.
// 63 veľkých detailov v termíne, ostatné po termíne. 9–10 trhov alebo menej
// na zápas je dostupných aj z pohľadov. Každý trh má vlastný čas potvrdenia.
function seed(matches, wave) {
  const fixtures = [], offers = Array.from({length: 36}, () => []);
  for (const [count, size] of [[50,180], [50,90], [100,30], [200,17], [200,6], [160,2], [145,1]]) {
    for (let k = 0; k < count; k++) {
      const i = fixtures.length, id = String(i), rank = (i * 137 + 17) % 905;
      const lead = rank < (wave ? 105 : 19) ? 1800 + rank * 10
        : rank < 32 ? 7200 : rank < 112 ? 21600 : rank < 213 ? 86400 : 200000;
      const age = i < 63 ? i % 60 : current.targetFor(lead) + 360 + (rank * 43) % 1800;
      const match = matches.observe(id, {start: base + lead, detailAt: base - age,
        detailCells: 2 * size, countTables: size}, base - age);
      const markets = [];
      for (let j = 0; j < size; j++) {
        const bulk = j < (i >= 100 && i < 174 ? 10 : 9);
        const offer = (i + 7 * j) % offers.length;
        const market = {at: bulk ? Math.max(match.detailAt, base - (offers.length - offer) * 6) : match.detailAt, bulk};
        if (bulk) offers[offer].push(market);
        markets.push(market);
      }
      fixtures.push({match, lead, markets, reads: 0});
    }
  }
  return {fixtures, offers};
}

function freshness(markets, now) {
  const bands = [0, 0, 0, 0], ages = [];
  let expired = 0, unknown = 0;
  for (const {at} of markets) {
    if (!Number.isFinite(at)) { unknown++; continue; }
    const age = now - at;
    assert.ok(age >= 0);
    ages.push(age);
    bands[(age >= 30) + (age >= 120) + (age >= 600)]++;
    if (age > ttl) expired++;
  }
  ages.sort((a, b) => a - b);
  const measured = bands.reduce((a, b) => a + b, 0);
  return {bands, measured, unknown, expired, p95: Math.ceil(ages[Math.ceil(measured * .95) - 1])};
}

function plan(fixtures, at) {
  const rows = {}, native_due = {}, wanted = [];
  for (const {match, markets} of fixtures) {
    if (at - match.detailAt >= ttl) wanted.push(match.id);
    let due = 0, bulk = 0, oldest = Infinity, stale = 0, left = 0;
    for (const m of markets) {
      if (m.at <= match.detailAt) left += 2;
      oldest = Math.min(oldest, m.at);
      if (at - m.at >= ttl - 120) { due++; if (m.bulk) bulk++; }
      if (at - m.at > ttl) stale++;
    }
    // Obe otvorené bunky trhu sa vracajú spolu, alebo ani jedna.
    match.remainingDetail = {size: left};
    rows[match.id] = [markets.length, due, bulk, oldest + ttl, due - bulk, 0];
    if (stale) native_due[match.id] = [oldest, stale * 2]; // dva výbery na trh
  }
  return {at, wanted: {tipsport: wanted}, scheduling: {tipsport: {rows, native_due}}};
}

// Rovnaká brzda ako 23.12.: 429 / Retry-After 0, minimálne 60 s pauza a 0,75×
// tempo. Po pauze konzervatívne bez ďalšieho zrýchlenia. Bez siete a bez uloženého stavu.
async function limitedSlots() {
  const t = base + 480, limit = 0.6233934261690253, rate = limit / .9;
  let now = t, requests = 0;
  const col = new TipsportCollector({now: () => now, cfg: {}, networkPaced: true,
    bookConfig: {effective_ceiling_rps: 10, technical_max_rps: 10, initial_rps: rate, workers: 1},
    off: () => false, load: () => ({}), save: () => {}, say: () => {},
    evalAsync: async () => {
      requests++;
      return {s: 429, http_status: 429, retry: '0', content_type: 'application/json', error_code: 'API_RATE_LIMIT_REACHED'};
    }});
  assert.equal((await col.runDetail('101')).outcome, 'rate_limited');
  assert.equal(col.blockedUntil, t + 60);
  assert.ok(Math.abs(col.adaptive.limit - limit) < 1e-8);
  now = t + 59;
  assert.equal((await col.runDetail('102')).outcome, 'no_request');
  assert.equal(requests, 1);
  const events = [];
  let discovery = base, i = 0;
  for (let at = base; at < base + duration;) {
    const rps = at < t ? rate : col.rate;
    const done = at + 1 / rps;
    if (at < t && done >= t) {
      events.push({now: at, done: t, slot: 'limited', budgetRps: rate * .75});
      at = col.blockedUntil;
      continue;
    }
    if (done > base + duration) break;
    const slot = at >= discovery + 60 ? 'discovery' : i % 4 === 1 ? 'view' : i % 50 === 0 ? 'verify' : 'detail';
    if (slot === 'discovery') discovery = done;
    events.push({now: at, done, slot, budgetRps: rps * .75});
    i++;
    at = done;
  }
  return events;
}

function replay({MatchBook, ViewBook, planNext, pickLane, pickDetail}, events, wave) {
  const matches = new MatchBook(), views = new ViewBook(), discovery = {complete: true, finishedAt: base};
  const {fixtures, offers} = seed(matches, wave);
  const all = fixtures.flatMap(f => f.markets), near = fixtures.filter(f => f.lead < 3600).flatMap(f => f.markets);
  const snapshot = now => {
    assert.ok(fixtures.every(f => f.match.start === base + f.lead && f.match.start > now));
    const workload = TipsportCollector.prototype.workload.call({matches, notFoundAt: new Map(), d: {now: () => now}});
    return {...workload, market: freshness(all, now), near: freshness(near, now)};
  };
  const initial = snapshot(base), history = [], lanes = [], counts = {detail: 0, view: 0, discovery: 0};
  const nearAges = [], discoveryAt = [base];
  let nearExpired = 0, expired = 0, samples = 0;
  for (const [i, {now, done, slot, budgetRps}] of events.entries()) {
    // Vstupný rozpočet už nezahŕňa vyhradené pohľady. Discovery odpočíta planner.
    const w = planNext({now, matches, views, discovery, plan: plan(fixtures, now), budgetRps});
    const job = pickDetail(w.detailJobs, history, w.shares);
    const lane = pickLane({verify: slot === 'verify', discovery: slot === 'discovery', view: slot === 'view', detail: !!job}, lanes);
    assert.equal(lane, slot === 'limited' ? 'detail' : slot);
    lanes.push(lane);
    counts[slot] = (counts[slot] || 0) + 1;
    if (lane === 'detail') history.push(job);
    if (slot === 'limited') {
      matches.get(job.id).detailBackoffUntil = done + 10;
      continue; // neúspešný detail nič nepotvrdí
    }
    if (lane === 'detail' || lane === 'verify') {
      const f = fixtures[lane === 'verify' ? counts.verify % 10 : Number(job.id)];
      f.reads++;
      f.match.detailAt = done;
      for (const m of f.markets) m.at = done;
    } else if (lane === 'view') {
      for (const m of offers[counts.view % offers.length]) m.at = done;
    } else {
      discovery.finishedAt = done; // iba katalóg; neobnovuje ceny
      discoveryAt.push(done);
    }
    if (i % 40 === 39) {
      const local = freshness(near, done);
      nearAges.push(local.p95);
      samples++;
      nearExpired += local.expired;
      expired += all.reduce((n, m) => n + (done - m.at > ttl), 0);
    }
  }
  const final = snapshot(base + duration);
  discoveryAt.push(base + duration);
  const discoveryGap = Math.ceil(Math.max(...discoveryAt.slice(1).map((t, i) => t - discoveryAt[i])));
  const far = fixtures.filter(f => f.lead >= 86400);
  const served = fs => fs.filter(f => f.reads).length;
  return {initial, final, counts, discoveryGap, nearWorstP95: Math.max(...nearAges.slice(5)),
    cohort: {fixtures: fixtures.length, markets: all.length, nearMarkets: near.length},
    samples, nearExpired, expired,
    unique: served(fixtures), farServed: served(far), farTotal: far.length, initialOverdueServed: served(fixtures.slice(63))};
}

const regular = availability.map((slot, i) => ({now: base + step * i, done: base + step * (i + 1),
  slot, budgetRps: .49 + 1 / 60}));
const previous = process.argv[2] ? await import(resolve(process.argv[2])) : null;
for (const [name, events, wave] of [['regular', regular, false], ['429-wave', await limitedSlots(), true]]) {
  const after = replay(current, events, wave);
  const before = previous && replay(previous, events, wave);
  console.log(JSON.stringify({name, after, before}));
  assert.equal(after.initial.overdue, 842);
  assert.equal(after.initial.market.expired, 6623);
  for (const s of [after.initial, after.final]) {
    assert.equal(s.pending, 905);
    assert.equal(s.market.measured, 21565);
    assert.equal(s.market.unknown, 0);
  }
  if (!wave) assert.deepEqual(after.counts, {detail: 812, discovery: 27, view: 277});
  else assert.ok(after.counts.limited === 1 && after.counts.verify > 0);
  assert.ok(after.discoveryGap <= (wave ? 125 : 62) && after.farServed > 0);
  assert.ok(after.final.overdue < after.initial.overdue);
  assert.equal(after.final.near.expired, 0);
  assert.ok(after.final.overdue < (wave ? 700 : 620));
  assert.ok(after.final.market.expired < (wave ? 10000 : 4000));
  if (before) {
    assert.deepEqual(after.initial, before.initial);
    assert.deepEqual(after.counts, before.counts);
    assert.equal(after.samples, before.samples);
    assert.ok(after.nearExpired <= before.nearExpired);
    assert.ok(after.final.overdue < before.final.overdue && after.expired < before.expired);
    assert.ok(after.final.market.expired < before.final.market.expired);
  }
}
