import assert from 'node:assert/strict';
import {MatchBook, ViewBook, planNext, pickDetail} from './tipsport-plan.mjs';

// Synthetic latency dip: existing details near the cutoff compete with first reads.
const now = 1800000000;
function replay(rate, lead, {stale = false, blocked = false, dd = 3, lag = false, onlyEdge = false, cfg = {}} = {}) {
  const matches = new MatchBook(), rows = {};
  for (let i = 0; i < 145; ++i) {
    const id = String(i);
    matches.observe(id, {start: now + 4000 + 45*i, countTables: 5}, now);
    rows[id] = [3, 0, 0, null, 0, 0];
  }
  matches.observe('144', {detailAt: now - (lag ? 5 : 270)}, now);
  if (lag) {
    matches.observe('145', {start: now + 10525, countTables: 5, detailAt: now - 270}, now);
    rows['145'] = [3, 3, 0, now + 35, 3, 0];
    if (lag === 'partial') dd = 1; // One unconfirmed detail-only key survives a fresh detail.
  }
  if (onlyEdge) {
    const {detailBudget} = planNext({now, matches, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, budgetRps: rate});
    for (let i = 0; i < detailBudget.cap - 2; i++) matches.get(String(i)).detailBackoffUntil = now + 10;
    matches.observe('143', {detailAt: now - 270}, now);
  }
  if (blocked) matches.get('144').detailBackoffUntil = now + 10;
  rows['144'] = [3, 3, 3-dd, now + lead, dd, 0];
  const plan = {at: now - (stale ? 61 : 0), scheduling: {tipsport: {rows}}, hot: {tipsport: ['143']}};
  const work = planNext({now, matches, cfg, views: new ViewBook(), discovery: {complete: true, finishedAt: now}, plan, budgetRps: rate});
  assert.equal(work.detailBudget.cap, work.detailBudget.working_set);
  assert.equal(work.detailBudget.deferred, (lag ? 146 : 145) - work.detailBudget.cap);
  if (lag) {
    assert.equal(work.detailJobs.length, work.detailBudget.cap);
    assert.ok(!work.detailJobs.some(j => j.id === '144'));
  }
  if (onlyEdge) assert.deepEqual(work.detailJobs.filter(j => j.never && j.id !== '143').map(j => j.id),
                                 [String(work.detailBudget.cap - 2)]);
  assert.equal(work.detailJobs.some(j => j.id === '143'), !stale);
  if (!stale) assert.equal(pickDetail(work.detailJobs, [], work.shares).id, '143', 'hot pred rezervou');
  return pickDetail(work.detailJobs.filter(j => j.id !== '143'), [], work.shares);
}
for (const rate of [0.47739, 0.50]) {
  assert.equal(replay(rate, 10, {lag:true}).id, '145');
  assert.equal(replay(rate, 10, {lag:'partial'}).id, '145');
  assert.notEqual(replay(rate, 30, {cfg:{detailTargets:[[2.5, 120], [12, 180]]}}).id, '144');
  assert.equal(replay(rate, 30).id, '144');
  if (rate === 0.47739) replay(rate, 30, {onlyEdge:true});
  for (const [lead, opts] of [[0], [61], [30, {stale:true}], [30, {blocked:true}], [30, {dd:0}]]) {
    assert.notEqual(replay(rate, lead, opts).id, '144');
  }
}
