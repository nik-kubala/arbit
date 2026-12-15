import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {observeSynottipDocument} from './synottip-document.mjs';

const origin = 'https://sport.synottip.sk';
const base = {resourceType: 'Document', frameId: 'main', responseStatusCode: 302,
  request: {method: 'GET', url: origin + '/', headers: {Cookie: 'secretCookie'}}};
function observed(responseHeaders, status = 302) {
  const s = new EventEmitter(), rows = [];
  observeSynottipDocument(s, 'main', origin, row => rows.push(row));
  const emit = (changes, child = null) => s.emit('Fetch.requestPaused', {...base, responseHeaders, ...changes}, child);
  emit({}, 'child'); emit({frameId: 'iframe'}); emit({resourceType: 'Fetch'}); emit({responseStatusCode: undefined});
  emit({request: {...base.request, url: 'https://other.invalid/'}});
  emit({responseStatusCode: status}); emit({});
  assert.equal(rows.length, 1);
  assert.ok(!JSON.stringify(rows).includes('secret'));
  return rows[0];
}
const header = (name, value) => ({name,value});
const row = observed([header('LoCaTion','/sk/najtipovanejsie?code=secretA#secretB'), header('Content-Type','text/html; x=secretC'),
  header('SET-cookie','x=secret'),header('Retry-After','120'),header('CF-Mitigated','challenge'),header('X-Other','secretD')]);
assert.deepEqual(row, {url: origin + '/', status:302, location:origin + '/sk/najtipovanejsie', relation:'same-origin', redacted:true,
  target_kind:'offer',
  mime:'text/html', cookie_header_seen:true, set_cookie_seen:true, retry_after_s:120, challenge:true});
assert.equal(observed([header('Location','/sk/login')]).redacted,false);
assert.equal(observed([header('Location','https://secretHost.invalid/secretPath')]).relation,'cross-origin');
const target = value => observed([header('Location', value)]);
assert.equal(target('/reset/secretToken').location, origin + '/reset/<redacted>');
assert.equal(target('/sk/kurzy/private-code/short').location, origin + '/sk/kurzy/<redacted>/<redacted>');
assert.equal(target('https://secret:secret@www.synottip.sk:43210/en/login?secret#secret').location,
  'https://www.synottip.sk/en/login');
assert.equal(target('//secret.synottip.sk/sk/login').location, 'https://<redacted>/sk/login');
assert.equal(target('http://sport.synottip.sk/live/secret/1234567').location,
  'http://sport.synottip.sk/live/<redacted>/<redacted>');
for (const part of ['abc', 'abcdef1234567890abcdef1234567890', 'a4d793de-fae1-428b-a861-f63249238a99',
  'eyJhbGciOiJIUzI1NiJ9.abc.xyz', '%73ecret', '%252Fprivate', 'private%2Flogin', 'sk;token=secret', 'ľubovoľné']) {
  const result = target(`/sk/${part}/offline?secret#secret`);
  assert.equal(result.location, origin + '/sk/<redacted>/offline');
  assert.equal(result.redacted, true);
}
for (const invalid of ['https://[broken', 'javascript:secret', '/a\r\nsecret', '/bad%zz', '', '/'.repeat(9000), null]) {
  assert.equal(target(invalid).relation, 'invalid');
  assert.equal(target(invalid).location, null);
}
const deep = target('/maintenance'.repeat(500));
assert.ok(deep.location.startsWith(origin + '/maintenance/'));
assert.ok(deep.location.length <= 160 && deep.redacted);
assert.ok(target('/najtipovanejsie'.repeat(100)).location.length <= 160);
assert.equal(target('/zapas/login').location, origin + '/zapas/<redacted>');
assert.equal(target('/reset/sk').location, origin + '/reset/<redacted>');
for (const [path, kind] of [
  ['/sk/login?secret', 'login'], ['/offline/', 'maintenance'], ['/challenge', 'challenge'],
  ['/live/secret-slug/1234567', 'live_route'], ['/liveish/secret/1234567', 'other'],
  ['/login/secret', 'other'], ['/secret?next=/login', 'other'], ['/zapas/secret', 'event_route'],
  ['https://www.synottip.sk:43210/secret', 'external'], ['https://secret.invalid/login', 'external'],
]) {
  const result = observed([header('Location', path)]);
  assert.equal(result.target_kind, kind);
  assert.doesNotMatch(JSON.stringify(result), /43210|1234567/);
}
assert.equal(observed([header('Location','https://secretUser:secretPass@sport.synottip.sk/login')]).redacted,true);
assert.equal(observed([header('Location','data:,secret')]).relation,'invalid');
assert.equal(observed([header('Location','/login'),header('Location','/sk')]).relation,'ambiguous');
assert.equal(observed([],200).relation,'absent');
// Regresia: null/poškodená CDP udalosť a hlavičky nesmú zhodiť pozorovateľ ani prepustiť case-insensitive CF-Mitigated.
{
  const s = new EventEmitter(), rows = [];
  observeSynottipDocument(s, 'main', origin, r => rows.push(r));
  s.emit('Fetch.requestPaused', null, null);
  s.emit('Fetch.requestPaused', {frameId: 'main', resourceType: 'Document', request: null, responseStatusCode: 302}, null);
  assert.equal(rows.length, 0);
  s.emit('Fetch.requestPaused', {
    ...base,
    responseHeaders: [null, {name: null, value: 'secretX'}, {name: 123, value: 'secretY'},
      {name: 'Content-Type', value: 42}, {name: 'CF-Mitigated', value: ' Challenge '},
      {name: 'Location', value: '/sk/login?token=secretZ'}],
  }, null);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].challenge, true, 'CF-Mitigated musí byť case-insensitive a orezané');
  assert.equal(rows[0].mime, null);
  assert.equal(rows[0].location, origin + '/sk/login');
  assert.ok(!JSON.stringify(rows).includes('secret'));
}
console.log('SYNOTtip document: root response only, single receipt, sanitized redirect, missing/ambiguous target and challenge OK');
