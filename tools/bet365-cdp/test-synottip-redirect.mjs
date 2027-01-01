// Chrome aj server sú izolované: všetky mená v prehliadači smerujú na lokálnu atrapu.
import assert from 'node:assert/strict';
import {execFileSync, spawn} from 'node:child_process';
import {once} from 'node:events';
import fs from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import os from 'node:os';
import path from 'node:path';
import {setTimeout as wait} from 'node:timers/promises';
import {gunzipSync} from 'node:zlib';
import {initial401State} from './synottip-auth401.mjs';
import {API, INIT_API} from './tipos.mjs';

const chrome = [process.env.CHROME_BIN, '/usr/bin/chromium', '/usr/bin/google-chrome',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'].find(p => p && fs.existsSync(p));
assert.ok(chrome, 'Nastav CHROME_BIN');
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'synot-redirect-'));
const profile = path.join(dir, 'profile');
const save = (name, data) => fs.writeFileSync(path.join(dir, name), JSON.stringify(data));
const requests = [], markers = [];
let browser, app, site, output = '';
const api = http.createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  if (req.url === '/api/ingest') {
    const {items} = JSON.parse(gunzipSync(Buffer.concat(chunks)));
    markers.push(...items.filter(i => i.url.endsWith('/__surebet_blocked')));
  }
  res.end(JSON.stringify({at: Date.now()/1000, wanted:{}, hot:{},
    generation: {synottip: 0}, capture_epoch: {synottip: '0123456789ab'}, accepted:1, ok:true}));
});
async function until(ok) {
  for (let i = 0; i < 250 && !ok(); i++) await wait(100);
  assert.ok(ok(), output);
}
try {
  execFileSync('openssl', ['req','-x509','-newkey','rsa:2048','-nodes','-keyout','k','-out','c','-days','1','-subj','/CN=localhost'], {cwd:dir, stdio:'ignore'});
  const categories = API + 'GetWebStandardCategories';
  site = https.createServer({key:fs.readFileSync(dir+'/k'), cert:fs.readFileSync(dir+'/c')}, async (req,res) => {
    if (req.headers.host !== 'sport.synottip.sk') return res.writeHead(404).end();
    requests.push([req.method, req.url, !!req.headers.cookie]);
    if (requests.length === 1) return res.writeHead(200, {'Content-Type':'text/html','Set-Cookie':'probe=1; Secure; Path=/'}).end('<title>OK</title>');
    if (req.url === INIT_API) return res.end(JSON.stringify({Result:1, Token:'local'}));
    if (req.url === categories) {
      let body = '';
      for await (const chunk of req) body += chunk;
      assert.equal(JSON.parse(body).Token, 'local');
      if (requests.length === 4) return res.writeHead(503, {'Retry-After':'420'}).end();
      return res.end(JSON.stringify({Result:1, ReturnValue:'ok'}));
    }
    res.writeHead(302, {Location:'/live/private-slug/1234567?private-key', 'Content-Type':'text/html'}).end();
  });
  for (const server of [site, api]) await once(server.listen(0,'127.0.0.1'), 'listening');
  browser = spawn(chrome, ['--headless=new','--remote-debugging-port=0','--user-data-dir='+profile,
    ...(process.platform === 'darwin' ? ['--use-mock-keychain'] : []),
    '--host-resolver-rules=MAP * 127.0.0.1:'+site.address().port+', EXCLUDE 127.0.0.1',
    '--ignore-certificate-errors','--no-first-run','--no-proxy-server','--disable-background-networking','about:blank'], {stdio:'ignore'});
  await until(() => fs.existsSync(profile+'/DevToolsActivePort'));
  const port = fs.readFileSync(profile+'/DevToolsActivePort','utf8').split('\n')[0];
  save('config.json', {sites:['synottip']});
  save('synottip-state.json', {adaptive_rate:{strikes:7,current:0.25}});
  save('synottip-auth401.json', initial401State());
  // Skutočná relácia na atrape. Posun hodín povolí rodič až po kontrole ticha počas každej brzdy.
  const preload = `import {TiposCollector} from './tipos.mjs';
    const real = Date.now;
    const interval = globalThis.setInterval;
    globalThis.setInterval = (fn, ms, ...args) => interval(fn, ms === 30000 ? 500 : ms, ...args);
    let offset = 0, round = 0;
    Date.now = () => real() + offset;
    process.on('message', seconds => { offset += seconds * 1000; });
    TiposCollector.prototype.step = async function() {
      if (++round === 1) {
        await this._bootstrap();
        this.limiter.brake(this.d.now(), 'latency');
      } else if (round === 2) {
        // Doruč úspešnú odpoveď kroku, až keď súbežné overenie čaká na permit.
        const rate = this.limiter, pace = rate.pace.bind(rate), evaluate = this.d.evalAsync;
        let verify;
        this.d.evalAsync = async expr => {
          const response = await evaluate(expr);
          this.d.evalAsync = evaluate;
          await new Promise(resolve => {
            rate.pace = off => {
              const waiting = pace(off);
              resolve();
              return waiting;
            };
            verify = this.verifyFixture({fixture_id: '123', force_fresh: true});
          });
          return response;
        };
        await this.get('GetWebStandardCategories', {});
        rate.brake(this.d.now(), 'latency');
        const result = await verify;
        rate.pace = pace;
        process.send({status: result.status, requests: this.stat.requests, fail: this.stat.fail,
          pageFail: this.pageFail, streak: rate.streak, samples: rate.n});
      } else await this.get('GetWebStandardCategories', {});
      // Aj mimo plánovača musí Fetch permit počas pauzy odmietnuť odoslanie.
      await this.d.evalAsync("fetch('/during-pause').then(() => true, () => false)");
      process.send(this.limiter.backoff - this.limiter.lastChange);
      return true;
    };`;
  app = spawn(process.execPath, ['--input-type=module','-e',preload+"await import('./main.mjs');"], {
    stdio:['ignore','pipe','pipe','ipc'],
    cwd:import.meta.dirname, env:{SUREBET_SERVER:'http://127.0.0.1:'+api.address().port, SUREBET_TOKEN:'local',
      SUREBET_CDP_PORT:port, SUREBET_CONFIG:dir+'/config.json', SUREBET_DATA_DIR:dir}});
  for (const stream of [app.stdout,app.stderr]) stream.on('data', b => { output += b; });
  const pauses = [];
  let verify;
  app.on('message', data => { if (typeof data === 'number') pauses.push(data); else verify = data; });
  const expected = [['GET','/',false],['POST',INIT_API,true]];
  for (const [i, seconds] of [300,300,420].entries()) {
    await until(() => pauses.length > i || markers.length > 0);
    if (i) expected.push(['POST',categories,true]);
    await wait(1200);
    assert.deepEqual(requests, expected);
    assert.equal(pauses[i], seconds);
    if (i === 1) {
      assert.deepEqual(verify, {status:'source_unavailable', requests:2, fail:0, pageFail:0, streak:0, samples:0});
      assert.match(output, /Synottip: požiadaviek 2 .*úspešné 2 .*tempo 0\.25\/s .*stojí ešte (300|29\d) s/);
    }
    app.send(seconds);
  }
  await until(() => markers.length > 0);
  await wait(5500); // ani po ďalšom takte slučky nesmie vzniknúť nová karta
  assert.equal(app.exitCode, null, output);
  assert.equal(app.signalCode, null);
  assert.equal(markers[0].data.status, 'redirect');
  assert.deepEqual(requests, [...expected, ['GET','/',false]]);
  const receipt = output.split('\n').find(line => line.includes('"status":302'));
  assert.ok(receipt);
  assert.doesNotMatch(receipt, /private-slug|private-key|1234567/);
  assert.equal(JSON.parse(receipt.slice(receipt.indexOf('{'))).target_kind, 'live_route');
  console.log('SYNOTtip: 2×300 s bez HTTP, jedna relácia; 503 Retry-After 420 s → nový kontext → 302 STOP bez follow');
} finally {
  for (const proc of [app,browser]) if (proc && proc.exitCode === null && !proc.signalCode) {
    const exit = once(proc,'exit'); proc.kill('SIGKILL'); await exit;
  }
  site?.close(); api.close();
  fs.rmSync(dir,{recursive:true,force:true,maxRetries:5});
}
