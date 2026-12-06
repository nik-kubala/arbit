// Len lokálna odpoveď brány, bez prehliadača a bez siete.
import assert from 'node:assert/strict';
import {gunzipSync} from 'node:zlib';
import {assertTipsportRoute, gatewayVerification, watchDocumentDenial} from './tipsport-gateway.mjs';

const item = {captured_at: 20, body: '{"request_started_at":19}', data: {match: {id: 42}}};
let response = {accepted: 0, rejected: {site_disabled: 1}, ok: true};
const calls = [];
const g = gatewayVerification(async (path, req) => {
  calls.push([path, req]);
  return {ok: true, json: async () => response};
});
assert.equal(await g.uploadVerified(item), false, 'HTTP 200 bez jedinej prijatej snímky nie je potvrdenie');
response = {accepted: 1, rejected: {}, ok: true};
assert.equal(await g.uploadVerified(item), true);
assert.deepEqual(JSON.parse(gunzipSync(calls[1][1].body)), {items: [item]});
await g.verifyResult('request-42', false, 'selection_not_offered');
assert.deepEqual(JSON.parse(calls.at(-1)[1].body), {request_id: 'request-42', ok: false, error: 'selection_not_offered'});
assert.equal(await gatewayVerification(async () => { throw Error('offline'); }).uploadVerified(item), false);
let listener;
const denied = [];
const session = {send: async () => ({frameTree: {frame: {id: 'main'}}}), on: (_, fn) => { listener = fn; }};
await watchDocumentDenial(session, status => denied.push(status));
const navigation = (frameId, status, headers = {}) => listener({frameId, type: 'Document', response: {status, headers}});
navigation('child', 403);
navigation('main', 200);
navigation('main', 429);
assert.deepEqual(denied, [429]);
navigation('main', 200, {'cf-mitigated': 'challenge'});
assert.deepEqual(denied, [429, 'challenge']);
const direct = {bookmaker: 'tipsport', enabled: false, error: null, source: 'direct'};
assert.throws(() => assertTipsportRoute(direct, 'unreadable-proxies.json'), /direct/);
assert.throws(() => assertTipsportRoute({...direct, bookmaker: 'tipos'}, ''), /Tipsport/);
assert.throws(() => assertTipsportRoute({...direct, enabled: true, source: 'proxies.json', credentialsRef: 'ref'}, 'routes'), /autentifik/);
for (const source of ['direct', 'proxies.json', 'bookmakers.json']) {
  assert.throws(() => assertTipsportRoute({...direct, source}, ''), /direct/);
}
assert.doesNotThrow(() => assertTipsportRoute({...direct, source: 'proxies.json', enabled: true}, 'routes'));
console.log('Tipsport: potvrdenie ingestu rozlišuje prijatú a odmietnutú snímku.');
