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
  res.end(JSON.stringify({at: Date.now()/1000, wanted:{}, hot:{}, accepted:1, ok:true}));
});
async function until(ok) {
  for (let i = 0; i < 250 && !ok(); i++) await wait(100);
  assert.ok(ok(), output);
}
try {
  execFileSync('openssl', ['req','-x509','-newkey','rsa:2048','-nodes','-keyout','k','-out','c','-days','1','-subj','/CN=localhost'], {cwd:dir, stdio:'ignore'});
  site = https.createServer({key:fs.readFileSync(dir+'/k'), cert:fs.readFileSync(dir+'/c')}, (req,res) => {
    if (req.headers.host !== 'sport.synottip.sk') return res.writeHead(404).end();
    requests.push([req.method, req.url, !!req.headers.cookie]);
    if (requests.length === 1) return res.writeHead(200, {'Content-Type':'text/html','Set-Cookie':'probe=1; Secure; Path=/'}).end('<title>OK</title>');
    res.writeHead(302, {Location:'/live/private-slug/1234567?private-key', 'Content-Type':'text/html'}).end();
  });
  for (const server of [site, api]) await once(server.listen(0,'127.0.0.1'), 'listening');
  browser = spawn(chrome, ['--headless=new','--remote-debugging-port=0','--user-data-dir='+profile,
    '--host-resolver-rules=MAP * 127.0.0.1:'+site.address().port+', EXCLUDE 127.0.0.1',
    '--ignore-certificate-errors','--no-first-run','--no-proxy-server','--disable-background-networking','about:blank'], {stdio:'ignore'});
  await until(() => fs.existsSync(profile+'/DevToolsActivePort'));
  const port = fs.readFileSync(profile+'/DevToolsActivePort','utf8').split('\n')[0];
  save('config.json', {sites:['synottip']});
  save('synottip-state.json', {adaptive_rate:{strikes:7,current:0.25}});
  save('synottip-auth401.json', initial401State());
  // Prvý zberový krok vyvolá skutočnú brzdu; preskočíme iba čas čakania, nie kontrolu pauzy.
  const preload = `import {TiposCollector} from './tipos.mjs';
    const real = Date.now, step = TiposCollector.prototype.step;
    TiposCollector.prototype._bootstrap = () => process.exit(91);
    TiposCollector.prototype.step = async function() {
      TiposCollector.prototype.step = step;
      this.limiter.brake(this.d.now(), 'latency');
      setTimeout(() => { Date.now = () => real() + 300000; }, 2500);
      return true;
    };`;
  app = spawn(process.execPath, ['--input-type=module','-e',preload+"await import('./main.mjs');"], {
    cwd:import.meta.dirname, env:{SUREBET_SERVER:'http://127.0.0.1:'+api.address().port, SUREBET_TOKEN:'local',
      SUREBET_CDP_PORT:port, SUREBET_CONFIG:dir+'/config.json', SUREBET_DATA_DIR:dir}});
  for (const stream of [app.stdout,app.stderr]) stream.on('data', b => { output += b; });
  await until(() => fs.existsSync(dir+'/synottip-state.json') && JSON.parse(fs.readFileSync(dir+'/synottip-state.json')).adaptive_rate.strikes === 8);
  const rate = JSON.parse(fs.readFileSync(dir+'/synottip-state.json')).adaptive_rate;
  assert.equal(rate.backoff - rate.lastChange, 300);
  await wait(1000);
  assert.equal(requests.length, 1);
  await until(() => markers.length > 0);
  await wait(5500); // ani po ďalšom takte slučky nesmie vzniknúť nová karta
  assert.equal(app.exitCode, null, 'automat skončil (91 = pokus o bootstrap)');
  assert.equal(app.signalCode, null);
  assert.equal(markers[0].data.status, 'redirect');
  assert.deepEqual(requests, [['GET','/',false],['GET','/',false]]);
  const receipt = output.split('\n').find(line => line.includes('"status":302'));
  assert.ok(receipt);
  assert.doesNotMatch(receipt, /private-slug|private-key|1234567/);
  assert.equal(JSON.parse(receipt.slice(receipt.indexOf('{'))).target_kind, 'live_route');
  console.log('SYNOTtip: 300 s → nový kontext bez cookie → 302 → redirect STOP, bez follow a bootstrapu');
} finally {
  for (const proc of [app,browser]) if (proc && proc.exitCode === null && !proc.signalCode) {
    const exit = once(proc,'exit'); proc.kill('SIGKILL'); await exit;
  }
  site?.close(); api.close();
  fs.rmSync(dir,{recursive:true,force:true,maxRetries:5});
}
