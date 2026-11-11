// Skúška zberača Tiposu proti skutočnému Chrome a ATRAPE stránky (žiadna stávkovka, žiadna sieť von).
// Chrome má adresu tipkurz.etipos.sk presmerovanú na miestny server, ktorý sa správa ako Tipos: pri načítaní stránky
// vydá kľúč relácie, stránka ho posiela vo svojich požiadavkách a API odpovedá len na požiadavky s platným kľúčom.
// Overuje sa: program si kľúč prečíta z prevádzky stránky, pýta sa po jednej požiadavke miernym tempom, odošle zoznamy
// štyroch športov aj detail hľadaného zápasu, kľúč nikam neposiela, a keď API prestane kľúč prijímať, po troch
// odmietnutiach stránku načíta znova (nič neskúša ďalej). Nakoniec odoslané dáta prečíta kód servera (Python).
// Spustenie: node tools/bet365-cdp/test-e2e-tipos.mjs
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import https from 'node:https';
import zlib from 'node:zlib';
import assert from 'node:assert/strict';
import {spawn, execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url)), REPO = path.join(HERE, '..', '..');
const chrome = ['/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser'].find(f => fs.existsSync(f));
if (!chrome) { console.log('tipos e2e: Chrome tu nie je – preskočené'); process.exit(0); }
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'tiposcdp-'));
execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', tmp + '/k.pem', '-out', tmp + '/c.pem', '-days', '1',
  '-subj', '/CN=tipkurz.etipos.sk'], {stdio: 'ignore'});

// Skutočná odpoveď detailu (volejbal, zápas 2990614). Detail je {1: odpoveď zoznamu} – vnútro sa dá použiť ako zoznam športu.
const SAMPLE = fs.readFileSync(path.join(REPO, 'surebet', 'testdata', 'tipos_detail_volejbal.b64'), 'utf8').trim();
const inner = (() => {
  const b = Buffer.from(SAMPLE, 'base64'); let p = 1, len = 0, s = 1, x;
  assert.equal(b[0], 0x0a);
  do { x = b[p++]; len += (x & 127) * s; s *= 128; } while (x & 128);
  return b.subarray(p, p + len).toString('base64');
})();
const EMPTY = Buffer.from([0x18, 0x00]).toString('base64');            // zoznam bez zápasov (počet 0)
const API = '/WebServices/Api/SportsBettingService.svc/';
const srv = {session: 0, pageLoads: 0, ours: [], inFlight: 0, maxInFlight: 0, denied: 0, okOurs: 0, tokens: [], expireAfter: 5, expired: false};
const token = () => 'Kluc' + String(srv.session).padStart(3, '0') + 'ABCDEFGHijklmnop_-0123456789';
const PAGE = `<!doctype html><meta charset="utf-8"><title>Tipos atrapa</title><body>Tipos atrapa<script>
(async () => {
  const post = (ep, body) => fetch('${API}' + ep, {method: 'POST', headers: {'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*'},
    body: JSON.stringify(body)}).then(r => r.json());
  const init = await post('GetLiveInitData', {LanguageID: 17, Token: ''});
  const tick = () => post('GetWebTopEvents', {LanguageID: 17, Token: init.Token, Top: 50, Skip: 0}).catch(() => {});
  tick(); setInterval(tick, 1500);
})();
</script>`;
const site = https.createServer({key: fs.readFileSync(tmp + '/k.pem'), cert: fs.readFileSync(tmp + '/c.pem')}, (q, s) => {
  if (q.method === 'GET' && q.url !== '/') { s.writeHead(404); return s.end(); }          // napr. ikona stránky
  if (q.method === 'GET') { srv.pageLoads++; s.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'}); return s.end(PAGE); }
  const chunks = [];
  q.on('data', c => chunks.push(c)).on('end', () => {
    let b = {}; try { b = JSON.parse(Buffer.concat(chunks)); } catch (_) {}
    const ep = q.url.slice(API.length), json = o => { s.writeHead(200, {'Content-Type': 'application/json'}); s.end(JSON.stringify(o)); };
    if (!q.url.startsWith(API)) { s.writeHead(404); return s.end(); }
    if (ep === 'GetLiveInitData') { srv.session++; srv.tokens.push(token()); return json({Result: 1, Token: token(), ReturnValue: null}); }
    const ours = b.Top === 1000 || 'EventID' in b;
    if (!ours) return json(b.Token === token() ? {Result: 1, Token: token(), ReturnValue: EMPTY} : {Result: 0, Token: null, ReturnValue: null});
    const call = {ep, body: b, start: Date.now(), end: 0, ok: false, accept: q.headers.accept || ''};
    srv.ours.push(call); srv.inFlight++; srv.maxInFlight = Math.max(srv.maxInFlight, srv.inFlight);
    setTimeout(() => {                                                  // odpoveď trvá 150 ms – súbežné požiadavky by sa prekryli
      srv.inFlight--; call.end = Date.now();
      if (b.Token !== token()) { srv.denied++; return json({Result: 0, Token: null, ReturnValue: null, Type: null}); }
      call.ok = true; srv.okOurs++;
      const rv = ep === 'GetWebStandardEventExt' ? SAMPLE : String(b.CategoryID) === '41' ? inner : EMPTY;
      json({Result: 1, Token: token(), ReturnValue: rv, Type: 'x'});
      // po piatich úspešných odpovediach relácia „vyprší“: starý kľúč prestane platiť (stránka o tom nevie)
      if (!srv.expired && srv.okOurs >= srv.expireAfter) { srv.expired = true; srv.session++; srv.tokens.push(token()); }
    }, 150);
  });
}).listen(0, '127.0.0.1');
const got = {items: [], badToken: 0};
const api = http.createServer((q, s) => {
  if (q.headers['x-ingest-token'] !== 'tajny-test') { got.badToken++; s.writeHead(403); return s.end(); }
  const chunks = [];
  q.on('data', c => chunks.push(c)).on('end', () => {
    if (q.url === '/api/ingest-wanted?source=cdp') {
      s.writeHead(200, {'Content-Type': 'application/json'});
      return s.end(JSON.stringify({at: Date.now() / 1000, wanted: {tipos: ['2990614']}, hot: {}}));
    }
    if (q.url === '/api/ingest') got.items.push(...JSON.parse(zlib.gunzipSync(Buffer.concat(chunks))).items);
    s.writeHead(200, {'Content-Type': 'application/json'}); s.end('{"ok":true}');
  });
}).listen(0, '127.0.0.1');
await new Promise(r => setTimeout(r, 200));
const sitePort = site.address().port, apiPort = api.address().port, cdpPort = 9300 + Math.floor(Math.random() * 500);
const browser = spawn(chrome, ['--headless=new', '--no-sandbox', '--disable-gpu', '--remote-debugging-port=' + cdpPort, '--user-data-dir=' + tmp + '/profile',
  '--host-resolver-rules=MAP tipkurz.etipos.sk 127.0.0.1:' + sitePort, '--ignore-certificate-errors', '--no-first-run', '--no-proxy-server', 'about:blank'], {stdio: 'ignore'});
let prog, out = '';
const cleanup = () => { try { prog?.kill(); } catch (_) {} try { browser.kill(); } catch (_) {} site.close(); api.close(); try { fs.rmSync(tmp, {recursive: true, force: true, maxRetries: 5, retryDelay: 300}); } catch (_) {} };
try {
  for (let i = 0; i < 50; i++) { try { if ((await fetch('http://127.0.0.1:' + cdpPort + '/json/version')).ok) break; } catch (_) {} await new Promise(r => setTimeout(r, 200)); }
  prog = spawn(process.execPath, [path.join(HERE, 'main.mjs')], {env: {...process.env, SUREBET_SERVER: 'http://127.0.0.1:' + apiPort, SUREBET_TOKEN: 'tajny-test', SUREBET_SITES: 'tipos',
    SUREBET_CDP_PORT: String(cdpPort), SUREBET_STATE: tmp + '/state.json'}});
  prog.stdout.on('data', d => { out += d; }); prog.stderr.on('data', d => { out += d; });
  const t0 = Date.now(), LIST = 'https://tipkurz.etipos.sk' + API + 'GetWebStandardEvents', DETAIL = 'https://tipkurz.etipos.sk' + API + 'GetWebStandardEventExt';
  const lists = id => got.items.filter(i => i.url === LIST && i.body === JSON.stringify({CategoryID: String(id)}));
  // 1. prvé kolo: štyri zoznamy + detail hľadaného zápasu; 2. relácia vyprší -> tri odmietnutia -> nové načítanie stránky -> zber pokračuje
  const want = () => [28, 31, 2, 41].every(id => lists(id).length >= 2) && got.items.filter(i => i.url === DETAIL).length >= 2 && srv.pageLoads >= 2;
  while (!want() && Date.now() - t0 < 100000) await new Promise(r => setTimeout(r, 250));
  const dbg = () => '\n' + JSON.stringify({pageLoads: srv.pageLoads, session: srv.session, denied: srv.denied, ok: srv.okOurs, calls: srv.ours.map(c => [c.ep.slice(14), c.body.CategoryID || c.body.EventID, c.ok]),
    items: got.items.map(i => [i.url.split('/').pop(), i.body])}) + '\n' + out;
  assert.ok(want(), 'program neposlal všetko očakávané:' + dbg());
  // --- čo išlo na server
  const det = got.items.find(i => i.url === DETAIL);
  assert.equal(det.body, '{"EventID":2990614}'); assert.equal(det.data.ReturnValue, SAMPLE); assert.deepEqual(Object.keys(det.data), ['ReturnValue']);
  assert.equal(lists(41)[0].data.ReturnValue, inner); assert.equal(lists(28)[0].data.ReturnValue, EMPTY);
  assert.ok(Math.abs(det.captured_at - Date.now() / 1000) < 120);
  const st = got.items.filter(i => i.url === 'https://tipkurz.etipos.sk/__surebet_state');
  assert.ok(st.length && st.every(i => i.data.site === 'tipos' && i.data.tab === 'automat'), 'stav zberača pre panel');
  assert.ok(got.items.every(i => i.url === LIST || i.url === DETAIL || /\/__surebet_state$/.test(i.url)), 'žiadne iné adresy');
  const all = JSON.stringify(got.items) + out;
  assert.ok(srv.tokens.length >= 3, 'atrapa vydala kľúče: ' + srv.tokens.length);
  for (const t of srv.tokens) assert.ok(!all.includes(t), 'kľúč relácie sa nesmie dostať na server ani do hlásení programu');
  assert.equal(got.badToken, 0);
  // --- ako sa program pýtal stránky
  assert.equal(srv.maxInFlight, 1, 'vždy len jedna požiadavka naraz');
  for (let i = 1; i < srv.ours.length; i++) assert.ok(srv.ours[i].start - srv.ours[i - 1].start >= 170 && srv.ours[i].start >= srv.ours[i - 1].end,
    'tempo najviac 5/s a ďalšia až po odpovedi na predošlú: ' + (srv.ours[i].start - srv.ours[i - 1].start) + ' ms');
  const first5 = srv.ours.slice(0, 5);
  assert.deepEqual(first5.map(c => c.ep), ['GetWebStandardEvents', 'GetWebStandardEvents', 'GetWebStandardEvents', 'GetWebStandardEvents', 'GetWebStandardEventExt'], 'najprv zoznamy, potom detail');
  assert.deepEqual(first5.slice(0, 4).map(c => c.body.CategoryID).sort(), ['2', '28', '31', '41']);
  const l0 = first5[0].body;
  assert.equal(l0.LanguageID, 17); assert.equal(l0.Top, 1000); assert.equal(l0.Skip, 0); assert.equal(l0.IncludeLiveCategories, false);
  assert.match(l0.From, /^\/Date\(\d{13}\+0100\)\/$/); assert.match(l0.To, /^\/Date\(\d{13}\+0100\)\/$/);
  assert.equal(Number(/\d{13}/.exec(l0.To)[0]) - Number(/\d{13}/.exec(l0.From)[0]), 32 * 3600e3, 'okno 32 hodín');
  assert.deepEqual({EventID: first5[4].body.EventID, UseLongPolling: first5[4].body.UseLongPolling, TimeStamp: first5[4].body.TimeStamp}, {EventID: 2990614, UseLongPolling: false, TimeStamp: 0});
  assert.ok(first5.every(c => c.ok && /application\/json/.test(c.accept)));
  // --- vypršaná relácia: presne tri odmietnuté požiadavky, potom nové načítanie stránky (žiadne ďalšie skúšanie starým kľúčom)
  assert.equal(srv.denied, 3, 'po troch odmietnutiach program prestane a načíta stránku znova:' + dbg());
  assert.equal(srv.pageLoads, 2);
  const after = srv.ours.slice(srv.ours.findLastIndex(c => !c.ok) + 1);
  assert.ok(after.length >= 5 && after.every(c => c.ok && c.body.Token === srv.tokens.at(-1)), 'po novom načítaní ide zber ďalej s novým kľúčom stránky');
  assert.match(out, /Tipos: stránka neodpovedá alebo jej relácia vypršala/);
  const state = JSON.parse(fs.readFileSync(tmp + '/tipos-state.json', 'utf8'));
  assert.equal(state.denied, 0, 'po úspešnej požiadavke sa počítadlo odmietnutí vynuluje');
  // --- to isté, čo dostal server, prečíta kód servera
  fs.writeFileSync(tmp + '/items.json', JSON.stringify(got.items));
  const py = execFileSync('python3', ['-c', `
import json, sys, pathlib
from surebet.providers import extension as ext, tipos
ext.ROOT = pathlib.Path(sys.argv[2]); ext._LATEST_CAPTURE.clear()
items = json.load(open(sys.argv[1]))
saved = sum(1 for it in items if ext.save_capture(it))
caps = [json.loads(f.read_text(encoding="utf-8")) for f in sorted((ext.ROOT / "tipos").glob("*.json"))]
evs = tipos.parse(caps)
print(json.dumps({"saved": saved, "files": len(caps), "state": "tipos" in json.loads((ext.ROOT / "collector_state.json").read_text()),
                  "events": [[e.id, e.sport, e.home, e.away, sorted(e.markets)] for e in evs]}))
`, tmp + '/items.json', tmp + '/ingest'], {cwd: REPO, encoding: 'utf8'});
  const r = JSON.parse(py.trim().split('\n').at(-1));
  assert.equal(r.saved, got.items.length, 'server prijal každú odoslanú položku');
  assert.equal(r.files, 5, 'štyri zoznamy + jeden detail'); assert.equal(r.state, true);
  assert.equal(r.events.length, 1);
  assert.deepEqual(r.events[0].slice(0, 4), ['tipos:2990614', 'volleyball', 'Volley Ljubljana', 'Orion Stars']);
  assert.ok(r.events[0][4].includes('h2h') && r.events[0][4].includes('set1_h2h') && r.events[0][4].some(k => k.startsWith('pts_totals_')), 'trhy: ' + r.events[0][4]);
  console.log(`tipos e2e: prešlo ✅ (požiadaviek na stránku ${srv.ours.length}, z toho odmietnutých ${srv.denied}, načítaní stránky ${srv.pageLoads}, trvanie ${((Date.now() - t0) / 1000).toFixed(0)} s)`);
} finally { cleanup(); }
process.exit(0);
