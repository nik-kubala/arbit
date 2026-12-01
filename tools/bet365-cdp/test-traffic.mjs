// Meranie prenosu kariet (traffic.mjs) proti skutočnému Chrome a miestnemu serveru (žiadna sieť von): bajty, ktoré
// server zapísal na sockety, sa musia zhodovať s počítadlami merača. Pokrýva gzip + chunked, POST, 404 s telom,
// prerušenú odpoveď, WebSocket (text + binárny rámec) a výmenu karty (nová relácia, rovnaké počítadlá).
// Spustenie: node tools/bet365-cdp/test-traffic.mjs   (CHROME_BIN = cesta k Chrome; bez Chrome sa preskočí)
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import zlib from 'node:zlib';
import crypto from 'node:crypto';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {Session, Tab, listTabs, newTab} from './cdp.mjs';
import {createMeter, NETWORK_PARAMS} from './traffic.mjs';

const PW = path.join(os.homedir(), 'Library/Caches/ms-playwright');
const cft = fs.existsSync(PW) ? fs.readdirSync(PW).filter(d => d.startsWith('chromium-')).sort().reverse()
  .flatMap(d => ['chrome-mac-arm64', 'chrome-mac'].map(m => path.join(PW, d, m, 'Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'))) : [];
const chrome = [process.env.CHROME_BIN, ...cft, '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser'].find(f => f && fs.existsSync(f));
if (!chrome) { console.log('test-traffic: Chrome tu nie je – preskočené'); process.exit(0); }

const JSON_BODY = Buffer.from(JSON.stringify({rows: Array.from({length: 3000}, (_, i) => ({id: i, odds: [1.5 + i % 7, 2.5, 3.1]}))}));
const GZ = zlib.gzipSync(JSON_BODY);
const PAGE = `<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,"><body><script>
(async () => {
  await (await fetch('/gz')).json();
  await (await fetch('/post', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({q: 'x'.repeat(5000)})})).text();
  await (await fetch('/missing')).text();
  try { await (await fetch('/abort')).text(); } catch (_) {}
  await new Promise(done => {
    const ws = new WebSocket('ws://' + location.host + '/ws');
    ws.binaryType = 'arraybuffer';
    let n = 0;
    ws.onmessage = () => { if (++n === 2) { ws.send('hello'); setTimeout(() => { ws.close(); done(); }, 200); } };
  });
  document.title = 'done';
})();
</script>`;

// Server: bajty na sockete (HTTP aj WS), oddelene pre spojenia povýšené na WebSocket.
const sockets = new Set(), wsSockets = new Set();
let wsWritten = 0, wsRead = 0, posted = 0;
const frame = (opcode, payload) => {
  const n = payload.length, head = n > 125 ? Buffer.from([0x80 | opcode, 126, n >> 8, n & 255]) : Buffer.from([0x80 | opcode, n]);
  return Buffer.concat([head, payload]);
};
const server = http.createServer((q, s) => {
  const chunks = [];
  q.on('data', c => chunks.push(c)).on('end', () => {
    if (q.url === '/') { s.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'}); return s.end(PAGE); }
    if (q.url === '/gz') {          // bez Content-Length = chunked, ako Fortuna/Cloudflare
      s.writeHead(200, {'Content-Type': 'application/json', 'Content-Encoding': 'gzip'});
      s.write(GZ.subarray(0, 1000)); return s.end(GZ.subarray(1000));
    }
    if (q.url === '/post') { posted = Buffer.concat(chunks).length; s.writeHead(200, {'Content-Type': 'text/plain'}); return s.end('ok'); }
    if (q.url === '/missing') { s.writeHead(404, {'Content-Type': 'text/plain'}); return s.end('nope'); }
    if (q.url === '/abort') {
      s.writeHead(200, {'Content-Type': 'text/plain', 'Content-Length': '10000'});
      s.write('y'.repeat(3000));
      return setTimeout(() => s.socket.destroy(), 150);
    }
    s.writeHead(404); s.end();
  });
});
server.on('connection', sock => sockets.add(sock));
server.on('upgrade', (q, sock) => {
  wsSockets.add(sock);
  const accept = crypto.createHash('sha1').update(q.headers['sec-websocket-key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
  sock.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  const before = sock.bytesWritten;
  sock.on('data', d => { wsRead += d.length; });
  const out = [frame(1, Buffer.from('é'.repeat(500))), frame(2, crypto.randomBytes(300))];
  for (const f of out) sock.write(f);
  wsWritten = out.reduce((n, f) => n + f.length, 0);
  assert.ok(before >= 0);
});
await new Promise(r => server.listen(0, '127.0.0.1', r));
const port = server.address().port, origin = `http://127.0.0.1:${port}`;

const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'traffic-cft-'));
const proc = spawn(chrome, ['--headless=new', `--user-data-dir=${profile}`, '--no-first-run', '--no-default-browser-check',
  '--remote-debugging-port=0', 'about:blank'], {stdio: 'ignore'});
const portFile = path.join(profile, 'DevToolsActivePort');
for (let i = 0; i < 300 && !(fs.existsSync(portFile) && fs.readFileSync(portFile, 'utf8').split('\n').length >= 2); i++) await new Promise(r => setTimeout(r, 100));
const base = 'http://127.0.0.1:' + fs.readFileSync(portFile, 'utf8').split('\n')[0];

try {
  let t = 0;
  const meter = createMeter({site: 'test', now: () => ++t});
  const open = async () => {
    const info = await newTab(base);
    const tab = new Tab(await new Session(info.webSocketDebuggerUrl).open());
    await tab.prepare();
    meter.attach(tab.s);
    await tab.s.send('Network.enable', NETWORK_PARAMS);
    return tab;
  };
  const run = async tab => {
    await tab.s.send('Page.navigate', {url: origin + '/'});
    for (let i = 0; i < 100; i++) {
      const {result} = await tab.s.send('Runtime.evaluate', {expression: 'document.title', returnByValue: true});
      if (result.value === 'done') break;
      await new Promise(r => setTimeout(r, 100));
    }
    await new Promise(r => setTimeout(r, 300));
  };
  const tab1 = await open();
  await run(tab1);
  tab1.s.close();
  const tab2 = await open();      // výmena karty: nová relácia, rovnaké počítadlá
  await run(tab2);
  const snap = meter.snapshot();
  tab2.s.close();
  const httpWritten = [...sockets].filter(s => !wsSockets.has(s)).reduce((n, s) => n + s.bytesWritten, 0);
  const httpRead = [...sockets].filter(s => !wsSockets.has(s)).reduce((n, s) => n + s.bytesRead, 0);
  const c = snap.c;
  console.log(JSON.stringify({c, httpWritten, httpRead, wsWritten, wsRead, posted, endpoints: snap.endpoints}, null, 1));
  // Po dvoch behoch: každý beh = stránka + 4 fetch požiadavky (presné bajty zo socketu).
  assert.equal(c.rx, httpWritten, 'rx = bajty, ktoré server zapísal na HTTP sockety');
  assert.equal(c.requests, 10);
  assert.equal(c.page_requests, 2);
  assert.equal(c.failed, 4, '404 + prerušená odpoveď, dvakrát');
  assert.equal(c.ws_rx, 2 * wsWritten, 'ws_rx = rámce servera');
  assert.equal(c.ws_frames, 6);
  assert.equal(c.ws_tx, 2 * (5 + 2 + 4), 'ws_tx = maskovaný rámec klienta');
  assert.ok(c.body >= 2 * (JSON_BODY.length + Buffer.byteLength(PAGE) + 2 + 4), 'dekomprimované telo');
  assert.ok(Math.abs(c.tx - httpRead) / httpRead < 0.25, `odhad tx ${c.tx} vs prečítané ${httpRead}`);
  assert.equal(snap.endpoints['api 127.0.0.1'].requests, 8);
  console.log('test-traffic: OK');
} finally {
  const exited = new Promise(r => proc.once('exit', r));
  proc.kill();
  await Promise.race([exited, new Promise(r => setTimeout(r, 5000))]);
  server.close();
  for (const s of sockets) s.destroy();
  fs.rmSync(profile, {recursive: true, force: true});
}
