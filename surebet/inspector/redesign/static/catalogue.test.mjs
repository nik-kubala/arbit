import assert from 'node:assert/strict';
import { cataloguePath, catalogueRows } from './catalogue.js';

assert.equal(cataloguePath('Synottip'), '/api/tree?bk=Synottip');
assert.throws(() => cataloguePath('Tipos&version=0'));
const quiet = { id: '1', src: 'archive', name: 'Žilina – Košice', comp: 'Liga', markets: 2 };
const live = { id: '1', src: 'live', name: 'Iný zápas' };
const data = { events: [quiet, live] };
assert.throws(() => catalogueRows({ events: [{ id: 'bad' }] }));
assert.deepEqual(catalogueRows(data, '  ŽILINA '), [quiet]);
assert.deepEqual(catalogueRows(data, '1'), [quiet, live]);
assert.throws(() => catalogueRows({ same: true }));
console.log('catalogue: OK');
