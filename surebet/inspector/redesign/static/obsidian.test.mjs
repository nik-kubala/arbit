import { test } from 'node:test';
import assert from 'node:assert/strict';
import { coverage } from './obsidian.js';

test('PREMATCH coverage counts source observations, not LIVE or unique events', () => {
  const sample = coverage({ 'NikeSK/prematch': 12, 'NikeSK/live': 99, 'MonacoBetSK/prematch': 0, 'Stake/prematch': 3 });
  assert.deepEqual(sample, { total: 15, peak: 12, sources: [['Niké', 12], ['MonacoBet', 0], ['Stake', 3]] });
});

test('a missing or malformed sample never reads as zero coverage', () => {
  for (const data of [null, {}, {'Stake/live': 2}, {'Stake/prematch': -1}, {'Stake/prematch': 2, 'NikeSK/prematch': null}]) {
    assert.equal(coverage(data), null);
  }
  assert.equal(coverage({'Stake/prematch': 0}).total, 0);
});
