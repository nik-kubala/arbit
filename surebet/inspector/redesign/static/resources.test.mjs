import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as resources from './resources.js';
import { metricSeries, resourceStatus, mountResources, memorySize, coverageNote, profileLabel, profileSource } from './resources.js';

test('S1 replay is visibly offline even for captures shorter than one second', () => {
  const record = { service: 'gateway', kind: 'network', at: 100000, duration_s: .00123123456, offline: true };
  assert.match(profileLabel(record), /Offline.*gateway.*Sieť.*1,2 ms/);
  assert.doesNotMatch(profileLabel({ ...record, offline: false }), /Offline/);
});

test('only known S1 provenance is shown, with network waiting distinguished from data transfer', () => {
  assert.match(profileSource('select'), /čakanie.*časových limitov/);
  assert.match(profileSource('tracemalloc'), /na konci/);
  assert.match(profileSource('memray'), /v maxime/);
  assert.equal(profileSource('private_marker'), profileSource(null));
});

test('historical rates preserve gaps, zero and binary units', () => {
  const data = { now: 5000, series: [
    { at: 1, read_bps: 1 }, { at: 2500, read_bps: 0 }, { at: 2600, read_bps: null },
    { at: 2800, read_bps: 1048576 }, { at: 5001, read_bps: 1 },
  ] };
  assert.deepEqual(metricSeries(data, '1h', 'read_bps'), [[2500, 0], [2600, null], [2800, 1]]);
  assert.deepEqual(metricSeries(data, '1h', 'cpu_pct'), []);
});

test('14-day memory is measured availability; CPU pressure is distinct from utilization', () => {
  const point = { at: 3600, available_mb: 9216, cpu_psi: 7 };
  const data = { now: 5000, ram: { '14d': [point] }, series: [{ at: 4000, cpu_pct: 73 }] };
  assert.deepEqual(metricSeries(data, '14d', 'available_mb'), [[3600, 9]]);
  assert.deepEqual(metricSeries(data, '14d', 'cpu_psi'), [[3600, 7]]);
  assert.deepEqual(metricSeries(data, '1h', 'cpu_pct'), [[4000, 73]]);
});

test('48 hours uses only C14 records and explicitly identifies gaps and sparse buckets', () => {
  const data = { now: 200000, series: [{ at: 180000, available_mb: 9999 }],
    ram: { '48h': [{ at: 36000, available_mb: 9216, minimum_mb: 8192, samples: 2 }] } };
  assert.deepEqual(metricSeries(data, '48h', 'minimum_mb'), [[36000, 8]]);
  assert.match(coverageNote(data, '48h'), /Neúplné.*1\/48/);
  data.ram['48h'] = Array.from({ length: 48 }, (_, i) => ({ at: 200000 - i * 3600, available_mb: 8500, samples: 3 }));
  assert.match(coverageNote(data, '48h'), /Neúplné/);
  data.ram['48h'] = [];
  assert.deepEqual(metricSeries(data, '48h', 'available_mb'), []);
});

test('a newly started Inspector identifies short history gaps separately from C14', () => {
  const data = { now: 5000, ram: { '1h': Array.from({ length: 12 }, (_, i) =>
    ({ at: 4850 - i * 300, available_mb: 9500 })) }, series: [{ at: 4990, cpu_pct: 10 }] };
  assert.match(coverageNote(data, '1h', 'cpu'), /Neúplné.*CPU/);
  assert.match(coverageNote(data, '1h', 'network'), /Neúplné.*Sieť/);
  data.series = Array.from({ length: 60 }, (_, i) => ({ at: 4990 - i * 60, cpu_pct: 0 }));
  assert.doesNotMatch(coverageNote(data, '1h', 'cpu'), /Neúplné/);
  data.series.splice(15, 3);
  assert.match(coverageNote(data, '1h', 'cpu'), /Neúplné.*CPU/);
});

test('5.001 s host cadence covers both long ranges; sparse or missing buckets remain incomplete', () => {
  for (const [range, count, step] of [['48h', 48, 3600], ['14d', 56, 21600]]) {
    const now = count * step;
    const points = Array.from({ length: count }, () => ({ available_mb: 9500, samples: 0 }));
    for (let at = 0; at < now; at += 5.001) {
      const p = points[Math.floor(at / step)];
      p.at = at;
      p.samples++;
    }
    const data = { now, ram: { [range]: points } };
    assert.doesNotMatch(coverageNote(data, range), /Neúplné/);
    assert.match(coverageNote({ ...data, incomplete: true }, range), /Neúplné/);
    points[2].samples -= 120;
    assert.match(coverageNote(data, range), /Neúplné/);
    points.splice(2, 1);
    assert.match(coverageNote(data, range), /Neúplné/);
  }
});

test('creation receipts alone never turn verify-latest green', () => {
  const b = { state: 'available', latest_at: 20, published: 2, count: 2 };
  for (const status of [undefined, 'unknown', 'failed', 'stale']) {
    const badge = resources.backupStatus({ ...b, verify_status: status, checked_at: 21 });
    assert.notEqual(badge.tone, 'success');
    if (status === 'failed') assert.equal(badge.tone, 'error');
  }
  const good = { ...b, verify_status: 'ok', checked_at: 21 };
  assert.equal(resources.backupStatus(good).tone, 'success');
  for (const change of [{ checked_at: null }, { checked_at: 19 }, { state: 'stale' }, { state: 'partial' }]) {
    assert.notEqual(resources.backupStatus({ ...good, ...change }).tone, 'success');
  }
});

test('no healthy state for unknown or stale host, or at/below the reserve', () => {
  const d = { state: 'fresh', monitor_state: 'fresh', current: { headroom_mb: 0 } };
  assert.equal(resourceStatus(d).tone, 'warning');
  d.current.headroom_mb = -1;
  assert.equal(resourceStatus(d).tone, 'error');
  d.current.headroom_mb = 5000;
  assert.equal(resourceStatus(d).tone, 'success');
  for (const bad of [null, {}, { ...d, current: {} }, { ...d, state: 'stale' },
                     { ...d, monitor_state: 'unavailable' }]) {
    assert.notEqual(resourceStatus(bad).tone, 'success');
  }
});

test('one MiB below the guard is never rounded to zero GiB', () => {
  assert.equal(memorySize(-1), '-1 MiB');
  assert.equal(memorySize(null), '–');
  assert.equal(memorySize(8192), '8 GiB');
});

test('unmount aborts a pending request and ignores its late response', async () => {
  const doc = new EventTarget();
  let resolve, signal, renders = 0;
  const root = { replaceChildren() { renders++; } };
  const stop = mountResources(root, { doc, load: s => {
    signal = s;
    return new Promise(done => { resolve = done; });
  } });
  stop();
  const before = renders;
  assert.equal(signal.aborted, true);
  resolve({ state: 'fresh' });
  await new Promise(done => setImmediate(done));
  assert.equal(renders, before);
});

test('a hidden panel starts no reads and aborts its active read until visible again', async () => {
  const doc = Object.assign(new EventTarget(), { hidden: true });
  const reads = [];
  const stop = mountResources({ replaceChildren() {} }, { doc, load: signal =>
    new Promise((resolve, reject) => {
      reads.push(signal);
      signal.addEventListener('abort', () => reject(signal.reason));
    }) });
  function show(visible) {
    doc.hidden = !visible;
    doc.dispatchEvent(new Event('visibilitychange'));
  }
  try {
    assert.equal(reads.length, 0);
    show(true);
    assert.equal(reads.length, 1);
    show(false);
    assert.equal(reads[0].aborted, true);
    await new Promise(done => setImmediate(done));
    show(true);
    assert.equal(reads.length, 2);
  } finally {
    stop();
  }
  show(true);
  assert.equal(reads.length, 2);
});
