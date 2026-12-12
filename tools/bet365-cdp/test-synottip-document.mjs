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
assert.equal(observed([header('Location','/reset/secretToken')]).location,origin+'/<redacted>');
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
console.log('SYNOTtip document: root response only, single receipt, sanitized redirect, missing/ambiguous target and challenge OK');
