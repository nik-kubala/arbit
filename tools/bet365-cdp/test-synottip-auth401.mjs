import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {SynottipAuth401, deniedScope, initial401State} from './synottip-auth401.mjs';

const dir = mkdtempSync(join(tmpdir(), 'sy401-'));
try {
  const file = join(dir, 'synottip-auth401.json');
  let t = 5000;
  const load = () => new SynottipAuth401(file, () => t);
  assert.throws(load, {code:'ENOENT'});
  const init = f => writeFileSync(f, JSON.stringify(initial401State()), {mode:0o600, flag:'wx'});
  init(file);
  let window = load();
  const op = 'GetWebStandardEvents';
  const event = (category, at = t) => ({id: randomUUID(), at, status: 401,
    scope: deniedScope(op, {CategoryID: String(category)}), operation: op,
    category, skip: 100, top: 100, mode: 'F2', game_ids: 3});
  const first = event(28);
  assert.equal(window.record(first, 0), 'observe');
  assert.equal(window.snapshot().remaining, 9);
  assert.equal(window.held(op, {CategoryID: '28', Skip: 100}), true);
  assert.equal(window.held(op, {CategoryID: '31', Skip: 100}), false);
  assert.equal(window.record(first, 0), 'duplicate');
  assert.equal(window.record({...first, id: first.id.toUpperCase()}, 0), 'duplicate', 'UUID dedup musí byť case-insensitive');
  assert.throws(() => window.record({...first, id: [randomUUID()]}, 0), /Neplatný pôvod/);
  assert.throws(() => deniedScope(op, null), /Neznámy rozsah/);
  assert.throws(() => window.record(null, 0), /Neplatný pôvod/);
  window = load();
  assert.equal(window.record(first, 0), 'duplicate');
  assert.equal(window.snapshot().last.skip, 100);
  for (let n = 0; n < 8; n++) assert.equal(window.record(event(50 + n), 0), 'observe');
  assert.equal(window.snapshot().count, 9);
  assert.equal(window.stopped, false);
  const detail = {...event(2), scope: deniedScope('GetWebStandardEventExt', {EventID: 1001}), operation: 'GetWebStandardEventExt', category: null};
  assert.equal(window.record(detail, 900), 'stop');
  assert.equal(window.record(detail, 900), 'duplicate');
  window = load();
  assert.ok(window.stopped);
  t += 300;
  assert.equal(window.snapshot().count, 0);
  assert.equal(window.snapshot().last.operation, 'GetWebStandardEventExt');
  assert.ok(window.stopped, 'expirácia nie je ručné resume');
  assert.equal(window.record(first, 0), 'expired');
  assert.equal(window.snapshot().count, 0);
  const secondFile = join(dir, 'second.json');
  init(secondFile);
  window = new SynottipAuth401(secondFile, () => t);
  const a = event(28); window.record(a, 600); t += 299;
  window.record(event(31), 0); assert.equal(window.snapshot().count, 2);
  t++; assert.equal(window.snapshot().count, 1);
  assert.ok(window.paused, 'Retry-After platí aj po expirácii prvej 401');
  t += 300; assert.equal(window.paused, false);
  assert.equal(window.held(op, {CategoryID: '28'}), false, 'odmietnutá kategória nezmizne z bežného plánu natrvalo');
  const before = readFileSync(secondFile, 'utf8');
  for (const status of [200,403,407,429,'challenge',0]) {
    assert.throws(() => window.record({...event(1), status}, 0));
    assert.equal(readFileSync(secondFile,'utf8'), before);
  }
  writeFileSync(secondFile, '{'); assert.throws(() => new SynottipAuth401(secondFile, () => t));
  writeFileSync(secondFile, '{}'); assert.throws(() => new SynottipAuth401(secondFile, () => t));
  const unavailable = join(dir, 'unavailable.json');
  init(unavailable); window = new SynottipAuth401(unavailable, () => t);
  rmSync(dir, {recursive: true});
  assert.throws(() => window.record(event(1), 0), {code: 'ENOENT'});
  assert.ok(window.stopped && window.snapshot().storage_error, 'chyba zápisu zakáže ďalšiu požiadavku');
  console.log('SYNOTtip: dedup/reštart, 1/9/10, expirácia, trvalý STOP, iný rozsah a Retry-After OK');
} finally { rmSync(dir, {recursive: true, force: true}); }
