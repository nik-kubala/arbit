// Spúšťať na zostavenej integrácii: transportné hooky v tipos.mjs patria vlastníkovi spoločnej vetvy.
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {runInNewContext} from 'node:vm';
import {existsSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {SynottipAuth401, initial401State} from './synottip-auth401.mjs';
import {SITES, TiposCollector, INIT_API} from './tipos.mjs';

let status = 200, mime = 'application/json', headers = {}, invalid = false, calls = 0;
const server = createServer((req, res) => {
  calls++; req.resume(); res.writeHead(status, {'Content-Type': mime, ...headers});
  res.end(mime === 'text/html' ? '<!doctype html><html></html>' : invalid ? '[' : JSON.stringify(req.url === INIT_API
    ? {Result: 1, Token: 'localhost-session-only'} : {Result: 1, ReturnValue: 'CgAYAA=='}));
});
await new Promise(r => server.listen(0, '127.0.0.1', r));
const origin = `http://127.0.0.1:${server.address().port}`, dir = mkdtempSync(join(tmpdir(), 'sy401-http-'));
let file = 0, rejectUpload = false;
const uploaded = [], now = () => Date.now()/1000;
function make(st = {}) {
  const path = join(dir, String(file));
  if (!existsSync(path)) writeFileSync(path,JSON.stringify(initial401State()),{flag:'wx'});
  const auth401 = new SynottipAuth401(path, now);
  return new TiposCollector({site: SITES.synottip, networkPaced: true, auth401, now, sleep: async () => {},
    cfg: {}, load: () => st, save() {},
    plan: () => ({at: now(), generation: {synottip: 0}, capture_epoch: {synottip: '0123456789ab'}}), upload: async x => {
      if (rejectUpload) throw Error('localhost gateway: 401'); uploaded.push(x);
    }, evalAsync: e => runInNewContext(e, {fetch: (url, opts) => {
      const target = new URL(url, origin); assert.equal(target.origin, origin); return fetch(target, opts);
    }, crypto: globalThis.crypto, location: {hostname: SITES.synottip.host}, AbortSignal})});
}
try {
  let c = make({last_upstream_401: {request: {status: 401}}, blockedUntil: now()-100, cap: 0.25});
  assert.equal(c.d.auth401.snapshot().count, 0); assert.equal(c.rate, 0.25);
  await c.list(28); const lastGood = uploaded.at(-1); assert.ok(lastGood.captured_at > 0);
  status = 401; await c.list(28); assert.equal(c.d.auth401.snapshot().count, 1);
  assert.equal(c.blocked(), false); const afterDenial = calls;
  await c.list(28); assert.equal(calls, afterDenial, 'bez okamžitého opakovania tej istej kategórie');
  assert.equal(uploaded.at(-1), lastGood, 'žiadne nové potvrdenie ani prázdna náhrada za odmietnutý zoznam');
  status = 200; await c.list(31); assert.equal(c.d.auth401.snapshot().count, 1); assert.equal(JSON.parse(uploaded.at(-1).body).CategoryID, '31');
  invalid = true; await c.list(2); invalid = false; assert.equal(c.d.auth401.snapshot().count, 1);
  rejectUpload = true; await assert.rejects(c.list(41), /gateway/); rejectUpload = false; assert.equal(c.d.auth401.snapshot().count, 1);
  status = 401; const before = calls;
  await Promise.all([c.detail('123'), c.detail('123')]); assert.equal(calls, before+1); assert.equal(c.d.auth401.snapshot().count, 2);
  assert.equal(c.lastDetail.has('123'), false); assert.equal(c.verifyCache.has('123'), false);
  for (let id=50; id<57; id++) await c.list(id);
  assert.equal(c.d.auth401.snapshot().count, 9); assert.equal(c.blocked(), false);
  c = make(); status = 200; await c.list(31); assert.equal(c.d.auth401.snapshot().count, 9);
  status = 401; await c.list(100); assert.equal(c.blocked(), true); assert.equal(c.d.auth401.stopped, true);
  assert.equal(uploaded.filter(x => x.url.endsWith('/__surebet_blocked')).length, 1); assert.equal(uploaded.at(-1).data.threshold, 10);
  const atStop = calls; await make().list(99); assert.equal(calls, atStop);
  for (const [s,h,type,expected] of [[403,{},'application/json',403],[407,{},'application/json',407],
    [429,{'Retry-After':'2100'},'application/json',429],[401,{'CF-Mitigated':'challenge'},'text/html','challenge'],[200,{},'text/html','challenge']]) {
    file++; c = make(); status=200; headers={}; mime='application/json'; await c.list(28);
    const started=now(); status=s; headers=h; mime=type; await c.list(31);
    if (s === 407 && c.stat.lastStatus === 0) {
      // Fetch skrýva odpoveď proxy ako sieťovú chybu. Nie je to upstream 401. Samostatne over viditeľný stav z transportu.
      assert.equal(c.d.auth401.snapshot().count, 0);
      c.d.evalAsync = async () => JSON.stringify({s: 407}); await c.list(2);
    }
    assert.equal(c.d.auth401.snapshot().count,0); assert.ok(c.blocked(), `HTTP ${s}, ${type}, viditeľný výsledok: ${c.stat.lastStatus}`); assert.equal(uploaded.at(-1).data.status,expected);
    if (s===429) assert.ok(c.blockedUntil >= started + 2100);
  }
  file++; c=make(); status=401; headers={'Retry-After':'600'}; mime='application/json'; await c.list(28);
  assert.equal(c.d.auth401.snapshot().last.operation,'GetLiveInitData'); assert.equal(make().d.auth401.paused,true);
  const paused=calls; await c.list(31); assert.equal(calls,paused);
  console.log(`Loopback HTTP: ${calls} požiadaviek, 1/9/10, reštart, partial/failed bez potvrdenia, dedup detailu, nezávislé obmedzenia OK.`);
} finally { await new Promise(r => server.close(r)); rmSync(dir,{recursive:true,force:true}); }
