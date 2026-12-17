import assert from 'node:assert/strict';
import {MatchBook, ViewBook, planNext, pickDetail} from './tipsport-plan.mjs';

// Synthetic latency dip: existing details near the cutoff compete with first reads.
const now = 1800000000;
function replay(rate, lead, {stale = false, blocked = false, dd = 3} = {}) {
  const matches = new MatchBook(), rows = {};
  for (let i = 0; i < 145; ++i) {
    const id = String(i);
    matches.observe(id, {start: now + 4000 + 45*i, countTables: 5}, now);
    rows[id] = [3, 0, 0, null, 0, 0];
  }
  matches.observe('144', {detailAt: now - 270}, now);
  if (blocked) matches.get('144').detailBackoffUntil = now + 10;
  rows['144'] = [3, 3, 3-dd, now + lead, dd, 0];
  const plan = {at: now - (stale ? 61 : 0), scheduling: {tipsport: {rows}}, hot: {tipsport: ['143']}};
  const work = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan, budgetRps: rate});
  assert.equal(work.detailBudget.cap, work.detailBudget.working_set);
  assert.equal(work.detailBudget.deferred, 145 - work.detailBudget.cap);
  assert.equal(work.detailJobs.some(j => j.id === '143'), !stale);
  return pickDetail(work.detailJobs, [], work.shares);
}
for (const rate of [0.47739, 0.50]) {
  assert.equal(replay(rate, 30).id, '144');
  for (const [lead, opts] of [[0], [61], [30, {stale:true}], [30, {blocked:true}], [30, {dd:0}]]) {
    assert.notEqual(replay(rate, lead, opts).id, '144');
  }
}
