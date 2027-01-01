// Lokálny smoke transportného časovania cez skutočný Chrome (len loopback, žiadny bookmaker):
// rovnaké zapojenie ako main.mjs epizóda (scripts off + permit + ledger + wireTransportTiming).
// Dokazuje kauzálny rozklad: umelé rozpočtové čakanie 400 ms sa ukáže v queueWaitMs, nie vo
// requestLatencyMs; serverová odozva 120 ms sa ukáže v latencii; zamietnutá požiadavka sa nemeria.
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {Session, Tab, newWindowTab, version} from './cdp.mjs';
import {ResourceLedger} from './resource-ledger.mjs';
import {admitType, createBudgetPermit} from './browser-budget.mjs';
import {attachProxyAuth} from './proxy.mjs';
import {wireTransportTiming} from './transport-timing.mjs';
import {AdaptiveRate} from './adaptive-rate.mjs';

const sleep = ms => new Promise(r => setTimeout(r, ms));
const server = http.createServer((req, res) => {
  if (req.url === '/') { res.setHeader('content-type', 'text/html'); res.end('<html>ok</html>'); return; }
  if (req.url === '/api/slow') {
    setTimeout(() => { res.setHeader('content-type', 'application/json'); res.end('{"slow":true}'); }, 120);
    return;
  }
  res.setHeader('content-type', 'application/json');
  res.end('{"ok":true}');
});
server.listen(0, '127.0.0.1');
await once(server, 'listening');
const origin = `http://127.0.0.1:${server.address().port}`;
const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'tt-smoke-'));
const chrome = spawn(process.argv[2] || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  ['--headless=new', '--disable-background-networking', '--no-first-run', '--no-default-browser-check',
    ...(process.platform === 'darwin' ? ['--use-mock-keychain'] : []),
    '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'], {stdio: 'ignore'});
const exited = once(chrome, 'exit');
try {
  let port;
  for (let i = 0; i < 100 && !port; i++) {
    try { port = Number((await fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]); } catch { await sleep(100); }
  }
  assert.ok(port, 'samostatný Chrome má vlastný CDP port');
  const base = `http://127.0.0.1:${port}`;
  const t = await newWindowTab(base, false, null, {isolate: true});
  const tab = new Tab(await new Session(t.webSocketDebuggerUrl).open());
  const ledger = new ResourceLedger();
  let open = true;
  // Umelé rozpočtové čakanie: pace drží požiadavku 400 ms – simulácia budget waitu produkcie.
  const rate = new AdaptiveRate({now: () => Date.now() / 1000, sleep, cfg: {}, load: () => ({}), save: () => {}}, 'smoke', 1, 1, 10);
  const rtts = [];
  const col = {adaptive: rate, blocked: () => false, recordRtt: sec => rtts.push(sec)};
  rate.pace = () => new Promise(r => setTimeout(() => r(open), 400));
  const permit = createBudgetPermit({col, lost: () => !open, ledger});
  await tab.prepare({scripts: false});
  await attachProxyAuth(tab.s, null, permit, p => admitType(p, ledger.mainFrameId) && new URL(p.request.url).origin === origin);
  await ledger.attach(tab.s, {permit, origin});
  assert.ok(ledger.ready, ledger.incomplete);
  const timer = wireTransportTiming({session: tab.s, col});
  assert.ok(timer, 'transportné časovanie sa pripojilo');
  assert.equal(rate.transportTimed, true, 'regulátor v meracom režime');
  await tab.navigate(origin + '/');
  await sleep(500);

  const fetchApi = path => tab.evaluateAsync(`fetch('${path}').then(r=>r.text()).catch(()=>'blocked')`, 8000);
  assert.equal(await fetchApi('/api/a'), '{"ok":true}');
  assert.equal(await fetchApi('/api/slow'), '{"slow":true}');
  await sleep(300);
  // Zamietnutie rozpočtom: žiadna odpoveď, žiadne meranie navyše.
  const timedBefore = rate.timed;
  open = false;
  assert.equal(await fetchApi('/api/denied'), 'blocked');
  await sleep(400);
  assert.equal(rate.timed, timedBefore, 'zamietnutá požiadavka sa nikdy nemeria');

  assert.ok(rate.timed >= 2, 'dve úspešné API odpovede sa zmerali');
  assert.ok(rate.waitCount >= 2, 'queue wait vzorky existujú');
  const lat = [], waits = [];
  timer.onMeasurement = null;
  // Presné rozdelenie z histogramov cez surové merania – zopakujme ešte jednu rýchlu a jednu pomalú.
  open = true;
  const seen = [];
  timer.onMeasurement = (q, l) => seen.push({q, l});
  await fetchApi('/api/b');
  await fetchApi('/api/slow');
  await sleep(300);
  assert.equal(seen.length, 2);
  const [fast, slow] = seen;
  assert.ok(fast.q >= 300, `queue wait obsahuje umelých 400 ms budget waitu (je ${Math.round(fast.q)} ms)`);
  assert.ok(fast.l < 200, `latencia rýchlej odpovede je malá – bez budget waitu aj parsovania (je ${Math.round(fast.l)} ms)`);
  assert.ok(slow.l >= 100, `latencia pomalej odpovede nesie serverových 120 ms (je ${Math.round(slow.l)} ms)`);
  assert.ok(slow.l < 400, `ani pomalá latencia neobsahuje budget wait (je ${Math.round(slow.l)} ms)`);
  assert.ok(slow.q >= 300, 'queue wait pomalej tiež nesie budget wait');
  // Worker RTT sa kŕmilo raz za meranie transportnou latenciou (v sekundách), nie wall-clockom.
  assert.ok(rtts.length >= 2, 'recordRtt kŕmený pozorovateľom');
  assert.ok(rtts.every(x => x < 0.5), 'RTT vzorky sú transportné (bez 0,4 s queue waitu)');
  // Účtovníctvo a admission sa nemenia: granty sedia s prijatými požiadavkami servera, žiadne porušenie.
  assert.equal(ledger.incomplete, null, 'účtovníctvo bez porušenia');
  assert.ok(ledger.http.granted >= 4, 'permit granty bežia ako doteraz');
  console.log(`smoke transport-timing: queue wait ~${Math.round(fast.q)} ms vs latencia ${Math.round(fast.l)} ms (rýchla) / ${Math.round(slow.l)} ms (server 120 ms); deny nemeraný; rate.timed=${rate.timed}; RTT vzorky ${rtts.length}`);
  console.log('smoke-transport-timing.mjs: OK');
} finally {
  chrome.kill(); await exited;
  server.closeAllConnections(); server.close();
  await fs.rm(profile, {recursive: true, force: true, maxRetries: 3});
}
