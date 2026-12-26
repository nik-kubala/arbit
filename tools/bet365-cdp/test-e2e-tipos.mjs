// Offline: skutočný Chrome + main.mjs → miestna atrapa Tiposu a panela → Python save_capture/parse.
// Zberač si sám vyžiada anonymnú reláciu. Po dvoch úplných kolách musí prvé odmietnutie
// zastaviť zber bez nového načítania stránky alebo ďalšej žiadosti o reláciu.
// Spustenie: node tools/bet365-cdp/test-e2e-tipos.mjs
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import https from 'node:https';
import zlib from 'node:zlib';
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';
import {spawn, execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url)), REPO = path.join(HERE, '..', '..');
const chrome = [process.env.CHROME_BIN, '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser']
  .find(f => f && fs.existsSync(f));
assert.ok(chrome, 'tipos e2e: chýba Chrome (CHROME_BIN)');

// Syntetický GetWebStandardEvents podľa surebet/bookmakers/tipos/api.py (_SCHEMA)
// a surebet/providers/tipos.py (_game: Rate je float32). Žiadny záznam stránky.
function volleyball(start) {
  const vint = n => {
    const bytes = [];
    while (n >= 128) { bytes.push((n % 128) | 128); n = Math.floor(n / 128); }
    return Buffer.from([...bytes, n]);
  };
  const num = (field, n) => Buffer.concat([vint(field * 8), vint(n)]);
  const msg = (field, ...parts) => {
    const data = Buffer.concat(parts.map(p => typeof p === 'string' ? Buffer.from(p) : p));
    return Buffer.concat([vint(field * 8 + 2), vint(data.length), data]);
  };
  const odds = (id, label, price) => {
    const rate = Buffer.alloc(5);
    rate[0] = 3 * 8 + 5;
    rate.writeFloatLE(price, 1);
    return msg(4, msg(1, id), msg(2, label), rate, num(6, 2));
  };
  const game = (type, name, id, a, b) => msg(3, msg(1, String(type)), msg(2, name),
    msg(6, num(1, id), odds(`${id}1`, ...a), odds(`${id}2`, ...b), num(9, 2)), num(7, type));
  const group = msg(6, num(1, 1), msg(2, 'Zápas'),
    game(2, 'Víťaz zápasu', 101, ['1', 1.75], ['2', 2.1]),
    game(6, '1. set - Víťaz', 102, ['1', 1.8], ['2', 2.0]),
    game(197, 'Celkový počet bodov', 103, ['Pod (175,5)', 1.85], ['Nad (175,5)', 1.95]));
  const event = msg(5, num(1, 41001), msg(2, 'Modrí - Žltí'), msg(4, num(1, start)), group,
    msg(7, '410'), num(10, 3), num(14, 0));
  const league = msg(2, msg(1, msg(1, '410'), msg(2, 'Test liga'), event));
  const country = msg(4, msg(1, msg(1, '411'), msg(2, 'Test')), league);
  const sport = msg(1, msg(1, msg(1, '41'), msg(2, 'Volejbal')), country);
  return Buffer.concat([msg(1, sport), num(3, 1)]).toString('base64');
}
const start = Date.now() + 3600e3, VOLLEY = volleyball(start);
const EMPTY = Buffer.from([0x18, 0x00]).toString('base64');            // zoznam bez zápasov (počet 0)
const ORIGIN = 'https://tipkurz.etipos.sk';
const INIT = '/WebServices/ApiSession/SportsBettingSessionService.svc/GetLiveInitData';
const API = '/WebServices/Api/SportsBettingService.svc/';
const LIST = ORIGIN + API + 'GetWebStandardEvents', DETAIL = ORIGIN + API + 'GetWebStandardEventExt';
const STATE = ORIGIN + '/__surebet_state', BLOCKED = ORIGIN + '/__surebet_blocked';
const LIST_SEC = 5;
const srv = {pageLoads: 0, boots: [], calls: [], inFlight: 0, maxInFlight: 0, unexpected: 0};
const session = randomUUID(), ingest = randomUUID();
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'tiposcdp-'));
const env = {PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp, PHASE_B_LIVE_EXECUTION: '0', live_enabled: '0', AUTO_RELOGIN: '0'};
const config = path.join(tmp, 'config.json');
fs.writeFileSync(config, JSON.stringify({synottip: false, tipos_list_sec: LIST_SEC}));
execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', tmp + '/k.pem', '-out', tmp + '/c.pem', '-days', '1',
  '-subj', '/CN=tipkurz.etipos.sk'], {stdio: 'ignore', env});

const site = https.createServer({key: fs.readFileSync(tmp + '/k.pem'), cert: fs.readFileSync(tmp + '/c.pem')}, (q, s) => {
  if (q.method === 'GET' && q.url !== '/') { s.writeHead(404); return s.end(); }          // napr. ikona stránky
  if (q.method === 'GET') {
    srv.pageLoads++; s.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'});
    return s.end('<!doctype html><title>Tipos atrapa</title><body>Tipos atrapa</body>');
  }
  const chunks = [];
  q.on('data', c => chunks.push(c)).on('end', () => {
    const json = o => { s.writeHead(200, {'Content-Type': 'application/json'}); s.end(JSON.stringify(o)); };
    if (q.method !== 'POST' || (q.url !== INIT && ORIGIN + q.url !== LIST)) {
      srv.unexpected++; s.writeHead(404); return s.end();
    }
    const {Token, ...body} = JSON.parse(Buffer.concat(chunks));
    if (q.url === INIT) {
      srv.boots.push(body);
      return json({Result: 1, Token: session, ReturnValue: null});
    }
    const call = {body, start: Date.now(), end: 0, valid: Token === session, accept: q.headers.accept || ''};
    srv.calls.push(call); srv.inFlight++; srv.maxInFlight = Math.max(srv.maxInFlight, srv.inFlight);
    setTimeout(() => {                                                  // súbežné požiadavky by sa prekryli
      srv.inFlight--; call.end = Date.now();
      if (!call.valid || srv.calls.length > 8) return json({Result: 0, Token: null, ReturnValue: null, Type: null});
      json({Result: 1, Token: session, ReturnValue: body.CategoryID === '41' ? VOLLEY : EMPTY, Type: 'x'});
    }, 150);
  });
});
const got = {items: [], badToken: 0, blockedAt: 0, lastPlan: 0};
const api = http.createServer((q, s) => {
  if (q.headers['x-ingest-token'] !== ingest) { got.badToken++; s.writeHead(403); return s.end(); }
  const chunks = [];
  q.on('data', c => chunks.push(c)).on('end', () => {
    if (q.url === '/api/ingest-wanted?source=cdp') {
      got.lastPlan = Date.now();
      s.writeHead(200, {'Content-Type': 'application/json'});
      return s.end(JSON.stringify({at: got.lastPlan / 1000, wanted: {tipos: ['41001']}, hot: {}}));
    }
    if (q.url === '/api/ingest') {
      const {items} = JSON.parse(zlib.gunzipSync(Buffer.concat(chunks)));
      got.items.push(...items);
      if (items.some(i => i.url === BLOCKED)) got.blockedAt ||= Date.now();
    }
    s.writeHead(200, {'Content-Type': 'application/json'}); s.end('{"ok":true}');
  });
});
let browser, prog, out = '';
async function stop(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  const closed = once(child, 'close');
  child.kill();
  const timer = setTimeout(() => child.kill('SIGKILL'), 5000);
  try { await closed; } finally { clearTimeout(timer); }
}
try {
  await Promise.all([site, api].map(s => once(s.listen(0, '127.0.0.1'), 'listening')));
  const portFile = path.join(tmp, 'profile', 'DevToolsActivePort');
  browser = spawn(chrome, ['--headless=new', '--no-sandbox', '--disable-gpu', '--remote-debugging-port=0', '--user-data-dir=' + tmp + '/profile',
    '--host-resolver-rules=MAP tipkurz.etipos.sk 127.0.0.1:' + site.address().port + ', EXCLUDE 127.0.0.1, MAP * ~NOTFOUND', '--ignore-certificate-errors',
    '--no-first-run', '--no-proxy-server', '--disable-background-networking', 'about:blank'], {stdio: 'ignore', env});
  let cdpPort;
  for (let i = 0; i < 100 && !cdpPort && browser.exitCode === null; i++) {
    if (fs.existsSync(portFile)) cdpPort = Number(fs.readFileSync(portFile, 'utf8').split('\n')[0]);
    if (!cdpPort) await delay(100);
  }
  assert.ok(cdpPort, 'Chrome nesprístupnil CDP');
  prog = spawn(process.execPath, [path.join(HERE, 'main.mjs')], {cwd: tmp, env: {...env,
    SUREBET_SERVER: 'http://127.0.0.1:' + api.address().port, SUREBET_TOKEN: ingest, SUREBET_SITES: 'tipos',
    SUREBET_CDP_PORT: String(cdpPort), SUREBET_CONFIG: config, SUREBET_DATA_DIR: tmp, SUREBET_STATE: tmp + '/state.json'}});
  prog.stdout.on('data', d => { out += d; }); prog.stderr.on('data', d => { out += d; });
  const t0 = Date.now();
  // Po STOP musí automat ďalej čítať plán, ale ani v ďalšom intervale nesmie obnoviť zber.
  const stopped = () => got.blockedAt && got.lastPlan >= got.blockedAt + LIST_SEC * 1000;
  while (!stopped() && prog.exitCode === null && Date.now() - t0 < 25000) await delay(100);
  assert.ok(stopped(), `chýba STOP alebo ďalší plán (načítaní ${srv.pageLoads}, relácií ${srv.boots.length}, požiadaviek ${srv.calls.length}, položiek ${got.items.length})`);
  assert.equal(prog.exitCode, null);
  const state = fs.readFileSync(tmp + '/tipos-state.json', 'utf8'), denied = fs.readFileSync(tmp + '/denied.json', 'utf8');
  // Pred porovnaním obsahu, aby ani výpis neúspešného porovnania neobsahoval kľúč.
  assert.ok(!(JSON.stringify(got.items) + out + state + denied).includes(session), 'kľúč relácie nesmie opustiť zberač');
  assert.equal(srv.pageLoads, 1);
  assert.deepEqual(srv.boots, [{Version: 'SK-I', LanguageID: 17, AppType: 1, CanGetRightBanner: false}]);
  assert.equal(srv.unexpected, 0, 'len inicializácia a zoznamy');
  assert.equal(srv.calls.length, 9, 'dve úplné kolá a jediné odmietnutie');
  assert.equal(srv.maxInFlight, 1, 'vždy len jedna požiadavka naraz');
  for (const [i, call] of srv.calls.entries()) {
    if (i) {
      const prev = srv.calls[i - 1];
      assert.ok(call.start - prev.start >= 170 && call.start >= prev.end, 'tempo najviac 5/s a až po predošlej odpovedi');
    }
    assert.ok(call.valid && /application\/json/.test(call.accept));
    const b = call.body;
    assert.ok(Array.isArray(b.GameIds) && b.GameIds.length >= 2, 'v požiadavke sú čísla trhov');
    if (b.CategoryID === '41') assert.ok([2, 6, 197].every(id => b.GameIds.includes(id)));
    assert.equal(b.LanguageID, 17); assert.equal(b.Top, 1000); assert.equal(b.Skip, 0); assert.equal(b.IncludeLiveCategories, false);
    assert.match(b.From, /^\/Date\(\d{13}\+0100\)\/$/); assert.match(b.To, /^\/Date\(\d{13}\+0100\)\/$/);
    const from = Number(/\d{13}/.exec(b.From)[0]), to = Number(/\d{13}/.exec(b.To)[0]);
    assert.equal(to - from, 32 * 3600e3, 'okno 32 hodín');
    assert.ok(from <= start && start < to, 'zápas je v požadovanom okne');
  }
  for (const i of [0, 4]) assert.deepEqual(srv.calls.slice(i, i + 4).map(c => c.body.CategoryID).sort(), ['2', '28', '31', '41']);
  const items = url => got.items.filter(i => i.url === url);
  assert.equal(items(DETAIL).length, 0, 'plné zoznamy: detaily sa nesťahujú');
  assert.equal(items(LIST).length, 8);
  for (const id of ['2', '28', '31', '41']) {
    const lists = items(LIST).filter(i => i.body === JSON.stringify({CategoryID: id}));
    assert.equal(lists.length, 2);
    for (const i of lists) {
      assert.deepEqual(i.data, {ReturnValue: id === '41' ? VOLLEY : EMPTY});
      assert.ok(Math.abs(i.captured_at - Date.now() / 1000) < 120);
    }
  }
  const st = items(STATE);
  assert.ok(st.length && st.every(i => i.data.site === 'tipos' && i.data.tab === 'automat'), 'stav zberača pre panel');
  assert.ok(got.items.every(i => [LIST, STATE, BLOCKED].includes(i.url)), 'žiadne iné adresy');
  assert.equal(got.badToken, 0);
  assert.equal(items(BLOCKED).length, 1);
  const block = items(BLOCKED)[0].data;
  assert.equal(block.status, 'denied');
  assert.ok(block.until >= srv.calls.at(-1).end + 1800e3, 'STOP aspoň 30 minút');
  assert.equal(JSON.parse(state).blockedUntil * 1000, block.until);
  assert.equal(JSON.parse(denied).tipos.status, 'denied');
  assert.ok(out.includes('Tipos: HTTP denied'), 'zberač ohlásil odmietnutie');
  const tabs = await (await fetch(`http://127.0.0.1:${cdpPort}/json/list`)).json();
  assert.ok(!tabs.some(t => t.url.startsWith(ORIGIN)), 'karta sa po STOP zatvorila');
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
                  "blocked": json.loads((ext.ROOT / "blocked.json").read_text())["tipos"]["status"],
                  "events": [[e.id, e.sport, e.home, e.away, round(e.start.timestamp() * 1000),
                              {k: {o: [q.price for q in qs] for o, qs in m.items()} for k, m in e.markets.items()}] for e in evs]}))
`, tmp + '/items.json', tmp + '/ingest'], {cwd: tmp, env: {...env, PYTHONPATH: REPO, PYTHONDONTWRITEBYTECODE: '1'}, encoding: 'utf8', stdio: 'pipe'});
  const r = JSON.parse(py.trim().split('\n').at(-1));
  assert.equal(r.saved, got.items.length, 'server prijal každú odoslanú položku');
  assert.equal(r.files, 4, 'štyri zoznamy'); assert.equal(r.state, true); assert.equal(r.blocked, 'denied');
  assert.deepEqual(r.events, [['tipos:41001', 'volleyball', 'Modrí', 'Žltí', start, {
    h2h: {home: [1.75], away: [2.1]}, set1_h2h: {home: [1.8], away: [2.0]}, 'pts_totals_175.5': {under: [1.85], over: [1.95]},
  }]]);
  console.log(`tipos e2e: prešlo ✅ (${items(LIST).length} zoznamov, ${items(BLOCKED).length} STOP, ${r.events.length} zápas, ${r.saved} uložených položiek)`);
} finally {
  await stop(prog); await stop(browser);
  site.close(); api.close();
  fs.rmSync(tmp, {recursive: true, force: true, maxRetries: 5, retryDelay: 300});
}
