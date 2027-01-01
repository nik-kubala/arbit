// Skúška celého programu proti skutočnému Chrome a ATRAPE stránky (žiadna stávkovka, žiadna sieť von).
// Chrome má adresu www.365365104.com presmerovanú na miestny server. Spustenie: node tools/bet365-cdp/test-e2e.mjs
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import https from 'node:https';
import zlib from 'node:zlib';
import assert from 'node:assert/strict';
import {spawn, execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const chrome = [process.env.CHROME_BIN, '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser']
  .find(f => f && fs.existsSync(f));
if (!chrome) { console.log('bet365-cdp e2e: Chrome tu nie je – preskočené'); process.exit(0); }
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'b365cdp-'));
execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', tmp + '/k.pem', '-out', tmp + '/c.pem', '-days', '1',
  '-subj', '/CN=www.365365104.com'], {stdio: 'ignore'});

// Atrapa: obsah sa vykreslí LEN pri načítaní stránky (zmena adresy za # ho nezmení – ako zaseknutá stránka Bet365).
const PAGE = `<!doctype html><meta charset="utf-8"><body><script>
const h = decodeURIComponent(location.hash.slice(1)), m = /\\/E(\\d+)\\//.exec(h), names = {111: ['Alfa', 'Beta'], 222: ['Gama', 'Delta']};
setTimeout(() => {
  if (/^\\/AC\\/B1\\/C1\\/D1002\\/G40\\/J99\\//.test(h)) {
    document.body.innerHTML = '<div role="main"><div class="g"><span>Liga X</span><span>1</span><span>X</span><span>2</span>' + [0, 1, 2].map(i =>
      '<div class="row"><span class="ycl-e1bd80">Dom' + i + '</span><span class="ycl-e1bd80">Host' + i + '</span><span class="ycl-324e57">1' + i + ':00</span>' +
      '<span class="rgl-4a5de5">2.10</span><span class="rgl-4a5de5">3.30</span><span class="rgl-4a5de5">3.50</span></div>').join('') + '</div></div>';
  } else if (m && names[m[1]]) {
    const [a, b] = names[m[1]];
    document.body.innerHTML = '<div role="main"><div class="mrb-713450">' + a + ' v ' + b + '</div><div class="mrb-383c54">11 nov 11:00</div>' +
      '<div class="rrb-48"><div class="rrb-e638">Konečný výsledok</div>' + [[a, '1.45'], ['Remíza', '4.20'], [b, '5.75']].map(x =>
      '<div class="rrb-b0"><span class="rgl-c1e976">' + x[0] + '</span><span class="rgl-4a5de5">' + x[1] + '</span></div>').join('') + '</div></div>';
  } else document.body.innerHTML = '<div role="main">Táto stránka už nie je k dispozícii</div>';
}, 300);
</script>`;
let pageLoads = 0;
const site = https.createServer({key: fs.readFileSync(tmp + '/k.pem'), cert: fs.readFileSync(tmp + '/c.pem')}, (q, s) => {
  pageLoads++; s.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'}); s.end(PAGE);
}).listen(0, '127.0.0.1');
const got = {items: [], beats: [], badToken: 0};
const start = Date.now() / 1000 + 3600;
const api = http.createServer((q, s) => {
  if (q.headers['x-ingest-token'] !== 'tajny-test') { got.badToken++; s.writeHead(403); return s.end(); }
  const chunks = [];
  q.on('data', c => chunks.push(c)).on('end', () => {
    const body = Buffer.concat(chunks);
    if (q.url === '/api/ingest-wanted?source=cdp') {
      s.writeHead(200, {'Content-Type': 'application/json'});
      return s.end(JSON.stringify({at: Date.now() / 1000, bet365: {enabled: true, version: 2, lists: ['J99'], list_sec: 60,
        targets: [{event_id: '222', home: 'Gama', away: 'Delta', start, markets: ['h2h'], priority: 1}, {event_id: '333', home: 'Zmizol', away: 'Zápas', start, markets: ['h2h']}],
        verify: [{event_id: '111', home: 'Alfa', away: 'Beta', start, markets: ['h2h'], verify_at: Date.now() / 1000 - 1}]}}));
    }
    if (q.url === '/api/ingest') got.items.push(...JSON.parse(zlib.gunzipSync(body)).items);
    if (q.url === '/api/extension-heartbeat') got.beats.push(JSON.parse(body));
    s.writeHead(200, {'Content-Type': 'application/json'}); s.end('{"ok":true}');
  });
}).listen(0, '127.0.0.1');
await new Promise(r => setTimeout(r, 200));
const sitePort = site.address().port, apiPort = api.address().port, cdpPort = 9300 + Math.floor(Math.random() * 500);
const browser = spawn(chrome, ['--headless=new', '--no-sandbox', '--disable-gpu', '--remote-debugging-port=' + cdpPort, '--user-data-dir=' + tmp + '/profile',
  ...(process.platform === 'darwin' ? ['--use-mock-keychain'] : []),
  '--host-resolver-rules=MAP * 127.0.0.1:' + sitePort + ', EXCLUDE 127.0.0.1', '--ignore-certificate-errors',
  '--no-first-run', '--no-proxy-server', '--disable-background-networking', 'about:blank'], {stdio: 'ignore'});
let prog, out = '';
const cleanup = () => { try { prog?.kill(); } catch (_) {} try { browser.kill(); } catch (_) {} site.close(); api.close(); try { fs.rmSync(tmp, {recursive: true, force: true, maxRetries: 5, retryDelay: 300}); } catch (_) {} };
try {
  for (let i = 0; i < 50; i++) { try { if ((await fetch('http://127.0.0.1:' + cdpPort + '/json/version')).ok) break; } catch (_) {} await new Promise(r => setTimeout(r, 200)); }
  fs.writeFileSync(tmp + '/config.json', JSON.stringify({sites: ['bet365', 'nike'], nike_hard_max_rps: 0}));
  prog = spawn(process.execPath, [path.join(HERE, 'main.mjs')], {env: {...process.env, SUREBET_SERVER: 'http://127.0.0.1:' + apiPort, SUREBET_TOKEN: 'tajny-test',
    SUREBET_CONFIG: tmp + '/config.json', SUREBET_CDP_PORT: String(cdpPort), SUREBET_DATA_DIR: tmp, SUREBET_STATE: tmp + '/state.json'}});
  prog.stdout.on('data', d => { out += d; }); prog.stderr.on('data', d => { out += d; });
  const t0 = Date.now(), has = f => got.items.some(f);
  const want = () => has(i => i.data?.event_id === '111' && i.data.markets?.[0]?.key === 'h2h') && has(i => i.data?.event_id === '222')
    && has(i => i.data?.schema === 'bet365-list-v1') && has(i => i.data?.schema === 'bet365-unavailable-v1') && got.beats.length > 0;
  while (!want() && Date.now() - t0 < 45000) await new Promise(r => setTimeout(r, 250));
  const first = got.items[0];
  assert.ok(want(), 'program neposlal všetko očakávané:\n' + JSON.stringify(got.items.map(i => [i.url, i.data?.schema, i.data?.event_id]), null, 1) + '\n' + out);
  assert.equal(first.data.event_id, '111', 'overenie tipu ide ako prvé');
  assert.deepEqual(first.data.markets[0].outcomes, {home: 1.45, draw: 4.2, away: 5.75});
  assert.match(first.url, /^https:\/\/www\.365365104\.com\/#\/AC\/B1\/C1\/D8\/E111\/F3\/I1\/$/);
  const e222 = got.items.find(i => i.data?.event_id === '222');
  assert.equal(e222.data.home, 'Gama', 'po zmene adresy v tej istej karte sa prečíta NOVÝ zápas, nie starý obsah');
  const list = got.items.find(i => i.data?.schema === 'bet365-list-v1');
  assert.equal(list.data.list, 'J99'); assert.equal(list.data.rows.length, 3); assert.equal(list.data.rows[1].home, 'Dom1');
  assert.equal(got.items.find(i => i.data?.schema === 'bet365-unavailable-v1').data.event_id, '333');
  const hb = got.beats.at(-1);
  assert.equal(hb.source, 'cdp'); assert.equal(hb.runner.active, true); assert.equal(got.badToken, 0);
  assert.ok(Math.abs(first.captured_at - Date.now() / 1000) < 60);
  const tabs = (await (await fetch('http://127.0.0.1:' + cdpPort + '/json/list')).json()).filter(t => t.type === 'page');
  assert.ok(tabs.every(t => !t.url.includes('nike.sk')), 'nulový tvrdý strop nesmie otvoriť stránku Niké');
  assert.equal(tabs.length, 5, 'program má presne štyri vlastné karty (piata je pôvodná prázdna)');
  console.log(`bet365-cdp e2e: prešlo ✅ (prvé overenie za ${((first.captured_at * 1000 - t0) / 1000).toFixed(1)} s, načítaní stránky ${pageLoads})`);
} finally { cleanup(); }
process.exit(0);
