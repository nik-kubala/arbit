// Offline konformné testy pre per-bookmaker fail-closed proxy v Node/CDP (`proxy.mjs`).
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  resolveSiteProxy,
  createIsolatedContextTarget,
  attachProxyAuth,
  redactProxyText,
} from './proxy.mjs';
import {assertTipsportRoute} from './tipsport-gateway.mjs';

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'sb-proxy-test-'));
const proxiesPath = path.join(tmp, 'proxies.json');
const secretsPath = path.join(tmp, 'proxy_secrets.json');
fs.writeFileSync(proxiesPath, JSON.stringify({
  bookmakers: {
    nike: {enabled: true, protocol: 'http', host: '127.0.0.1', port: 8888, credentials_ref: 'nike'},
    fortuna: {enabled: false, protocol: 'http', host: '', port: null},
  },
}));
fs.writeFileSync(secretsPath, JSON.stringify({nike: {username: 'u_nike', password: 'super_secret_pw'}}));

// 1. Nezávislé rozlíšenie per-site (nike má proxy, fortuna ostáva direct)
const nikeSpec = resolveSiteProxy('nike', {proxiesFile: proxiesPath});
assert.equal(nikeSpec.enabled, true);
assert.equal(nikeSpec.chromeProxyServer, 'http://127.0.0.1:8888');
assert.equal(nikeSpec.effectiveRoute, 'http://127.0.0.1:8888');
assert.equal(nikeSpec.username, 'u_nike');
assert.equal(nikeSpec.password, 'super_secret_pw');
const fortSpec = resolveSiteProxy('fortuna', {proxiesFile: proxiesPath});
assert.equal(fortSpec.enabled, false);
assert.equal(fortSpec.effectiveRoute, 'direct');

// 2. Izolovaný BrowserContext v CDP: neposiela proxyServer pri direct, posiela pri enabled
const calls = [];
const fakeSession = {
  async send(method, params) {
    calls.push({method, params});
    if (method === 'Target.createBrowserContext') return {browserContextId: 'ctx-nike-1'};
    if (method === 'Target.createTarget') return {targetId: 'tgt-nike-1'};
    return {};
  },
};
const created = await createIsolatedContextTarget(fakeSession, nikeSpec, {background: true});
assert.equal(created.browserContextId, 'ctx-nike-1');
assert.equal(created.targetId, 'tgt-nike-1');
assert.equal(calls[0].method, 'Target.createBrowserContext');
assert.equal(calls[0].params.proxyServer, 'http://127.0.0.1:8888');
assert.equal(calls[0].params.proxyBypassList, '<-loopback>');
assert.equal(calls[1].method, 'Target.createTarget');
assert.equal(calls[1].params.browserContextId, 'ctx-nike-1');

// 3. Fail-closed: ak createBrowserContext zlyhá, vyhodí chybu a NIKDY nespadne na priamy Target.createTarget
const failSession = {
  async send(method) {
    if (method === 'Target.createBrowserContext') throw new Error('proxy_context_refused');
    throw new Error('must_not_be_called');
  },
};
await assert.rejects(() => createIsolatedContextTarget(failSession, nikeSpec), /proxy_context_refused/);

// 4. CDP Fetch.authRequired bez logovania hesla
const authEvents = {};
const authSent = [];
const fakeTab = {
  async send(method, params) { authSent.push({method, params}); return {}; },
  on(evt, fn) { authEvents[evt] = fn; },
};
await attachProxyAuth(fakeTab, nikeSpec);
assert.equal(authSent[0].method, 'Fetch.enable');
await authEvents['Fetch.authRequired']({requestId: 'r1', authChallenge: {source: 'Proxy'}});
assert.equal(authSent[1].method, 'Fetch.continueWithAuth');
assert.equal(authSent[1].params.authChallengeResponse.username, 'u_nike');
assert.equal(authSent[1].params.authChallengeResponse.password, 'super_secret_pw');

// 4b. Regresia úniku: basic auth challenge samotného webu (source 'Server') NESMIE dostať proxy údaje – len CancelAuth.
await authEvents['Fetch.authRequired']({requestId: 'r2', authChallenge: {source: 'Server'}});
assert.equal(authSent[2].method, 'Fetch.continueWithAuth');
assert.equal(authSent[2].params.authChallengeResponse.response, 'CancelAuth');
assert.equal('username' in authSent[2].params.authChallengeResponse, false);
assert.equal('password' in authSent[2].params.authChallengeResponse, false);
assert.equal(JSON.stringify(authSent[2]).includes('super_secret_pw'), false);
assert.equal(JSON.stringify(authSent[2]).includes('u_nike'), false);

// 4c. Fail-closed: neznámy/chýbajúci zdroj challenge údaje tiež nedostane.
await authEvents['Fetch.authRequired']({requestId: 'r3'});
assert.equal(authSent[3].params.authChallengeResponse.response, 'CancelAuth');
assert.equal('username' in authSent[3].params.authChallengeResponse, false);

// 4d. Aj po zrušených challengoch musí proxy challenge údaje poslať správne (stav sa nekazí).
await authEvents['Fetch.authRequired']({requestId: 'r4', authChallenge: {source: 'Proxy'}});
assert.equal(authSent[4].params.authChallengeResponse.response, 'ProvideCredentials');
assert.equal(authSent[4].params.authChallengeResponse.username, 'u_nike');
// 4e. Plochá child relácia (OOPIF rámec): attachProxyAuth ju neobsluhuje – permit inštaluje
// resource-ledger.mjs na relácii dieťaťa, preto sa tu nesmie odoslať continue ani fail.
await attachProxyAuth(fakeTab, {enabled: false}, async () => true);
const beforeChild = authSent.length;
await authEvents['Fetch.requestPaused']({requestId: 'child-frame'}, 'child-session');
assert.equal(authSent.length, beforeChild, 'child požiadavku necháva ledgeru, nie tejto relácii');

// Rovnaká vstupná brána pre stránku aj jej API: odvolaná požiadavka neopustí prehliadač.
let admitted = false;
await attachProxyAuth(fakeTab, {enabled: false}, async () => admitted);
await authEvents['Fetch.requestPaused']({requestId: 'page'});
assert.equal(authSent.at(-1).method, 'Fetch.failRequest');
admitted = true;
await authEvents['Fetch.requestPaused']({requestId: 'api'});
assert.deepEqual(authSent.at(-1), {method: 'Fetch.continueRequest', params: {requestId: 'api'}});

// 5. Redigovanie
assert.equal(redactProxyText('http://u_nike:super_secret_pw@127.0.0.1:8888').includes('super_secret_pw'), false);
// 6. Stake Wave 2B: per-book rozlíšenie aj pre stake; chýbajúce tajomstvo -> fail-closed blocked, nie direct
fs.writeFileSync(proxiesPath, JSON.stringify({
  bookmakers: {
    nike: {enabled: true, protocol: 'http', host: '127.0.0.1', port: 8888, credentials_ref: 'nike'},
    stake: {enabled: true, protocol: 'http', host: 'proxy.local', port: 3128, credentials_ref: 'env:SUREBET_STAKE_TEST_MISSING'},
  },
}));
const stakeSpec = resolveSiteProxy('stake', {proxiesFile: proxiesPath});
assert.equal(stakeSpec.enabled, true);
assert.ok(stakeSpec.effectiveRoute.startsWith('blocked:missing_proxy_secret:'));
// Nezávislosť trasy: stake konfigurácia nemení nike a nike ostáva funkčná
assert.equal(resolveSiteProxy('nike', {proxiesFile: proxiesPath}).effectiveRoute, 'http://127.0.0.1:8888');
// Vypnutie stake je explicitná zmena iba jeho trasy
fs.writeFileSync(proxiesPath, JSON.stringify({bookmakers: {stake: {enabled: false}}}));
assert.equal(resolveSiteProxy('stake', {proxiesFile: proxiesPath}).effectiveRoute, 'direct');
for (const malformed of ['{', '{}', '{"bookmakers":[]}', '{"bookmakers":{"stake":{}}}']) {
  fs.writeFileSync(proxiesPath, malformed);
  assert.match(resolveSiteProxy('stake', {proxiesFile: proxiesPath}).effectiveRoute, /^blocked:/);
}
// Trasa je explicitná len s uloženou voľbou direct. Vypnutá proxy sama osebe voľbou nie je.
for (const [entry, allowed] of [[{}, false], [{enabled: false}, false], [{enabled: false, mode: 'direct'}, true],
  [{enabled: true, mode: 'direct'}, false]]) {
  fs.writeFileSync(proxiesPath, JSON.stringify({bookmakers: {tipsport: entry}}));
  const spec = resolveSiteProxy('tipsport', {proxiesFile: proxiesPath});
  if (!allowed) {
    assert.throws(() => assertTipsportRoute(spec, proxiesPath));
    continue;
  }
  assertTipsportRoute(spec, proxiesPath);
  const requests = [];
  await createIsolatedContextTarget({send: async (method, params) => {
    requests.push({method, params});
    return method === 'Target.createBrowserContext' ? {browserContextId: 'direct-context'} : {targetId: 'tab'};
  }}, spec);
  assert.equal(requests[0].params.proxyServer, 'direct://');
  assert.equal(requests[1].params.browserContextId, 'direct-context');
}
// Produktový tvar: uložená proxy (host/port/credentials_ref) je pri explicit-direct vypnutá a nepoužitá –
// záznam sa nemaže a poverenia zostávajú nedotknuté v proxy_secrets.json.
fs.writeFileSync(proxiesPath, JSON.stringify({bookmakers: {tipsport:
  {enabled: false, mode: 'direct', protocol: 'http', host: '82.39.79.14', port: 44159, credentials_ref: 'proxy:tipsport'}}}));
{
  const spec = resolveSiteProxy('tipsport', {proxiesFile: proxiesPath});
  assertTipsportRoute(spec, proxiesPath);
  assert.equal(spec.effectiveRoute, 'explicit-direct');
  assert.equal(spec.chromeProxyServer, 'direct://');
  assert.ok(!spec.username && !spec.password, 'priama trasa nesmie načítať uložené poverenia');
  assert.ok(!spec.credentialsRef, 'odkaz na tajomstvo sa pri priamej trase neprenáša');
}
fs.unlinkSync(proxiesPath);
assert.match(resolveSiteProxy('stake', {proxiesFile: proxiesPath}).effectiveRoute, /^blocked:/);
// 7. Response-stage pauza s responseErrorReason nesmie spustiť request-stage gate ani minúť permit.
{
  const events = {};
  const sent = [];
  let gateCalls = 0, permitCalls = 0;
  const sess = {
    on(m, fn) { events[m] = fn; },
    send: async (method, params) => { sent.push({method, params}); return {}; },
  };
  await attachProxyAuth(sess, {enabled: false}, async () => { permitCalls++; return true; }, () => { gateCalls++; return true; });
  await events['Fetch.requestPaused']({requestId: 'resp-ok', responseStatusCode: 200});
  assert.equal(gateCalls, 0);
  assert.equal(permitCalls, 0);
  assert.deepEqual(sent.at(-1), {method: 'Fetch.continueRequest', params: {requestId: 'resp-ok'}});
  await events['Fetch.requestPaused']({requestId: 'resp-err', responseErrorReason: 'Aborted'});
  assert.equal(gateCalls, 0, 'responseErrorReason nesmie spustiť request-stage gate');
  assert.equal(permitCalls, 0, 'responseErrorReason nesmie spotrebovať permit');
  assert.deepEqual(sent.at(-1), {method: 'Fetch.continueRequest', params: {requestId: 'resp-err'}});
  await events['Fetch.requestPaused']({requestId: 'req-1', request: {url: 'https://www.nike.sk/api'}});
  assert.equal(gateCalls, 1);
  assert.equal(permitCalls, 1);
  assert.deepEqual(sent.at(-1), {method: 'Fetch.continueRequest', params: {requestId: 'req-1'}});
}
fs.rmSync(tmp, {recursive: true, force: true});
console.log('test-proxy.mjs: OK (7 scenarios)');
