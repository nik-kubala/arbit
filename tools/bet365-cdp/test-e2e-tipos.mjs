// Offline: skutočný Chrome + main.mjs → miestna atrapa Tiposu a panela → Python save_capture/parse.
// Zberač si sám vyžiada anonymnú reláciu. Po dvoch úplných kolách musí prvé odmietnutie
// zastaviť zber bez nového načítania stránky alebo ďalšej žiadosti o reláciu.
// Spustenie: node tools/bet365-cdp/test-e2e-tipos.mjs
// macOS: Chrome for Testing v /Applications alebo CHROME_BIN priamo na jeho spustiteľný súbor.
// Linux: Chrome/Chromium. Neplatný explicitný CHROME_BIN sa nikdy nenahrádza inou cestou.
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
import {Session} from './cdp.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url)), REPO = path.join(HERE, '..', '..');
const mac = process.platform === 'darwin';
const defaults = mac ? ['/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing']
  : ['/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser'];
const chrome = (process.env.CHROME_BIN === undefined ? defaults : [process.env.CHROME_BIN]).find(f => {
  try { fs.accessSync(f, fs.constants.X_OK); return fs.statSync(f).isFile(); } catch { return false; }
});
assert.ok(chrome, `tipos e2e: nastav CHROME_BIN na spustiteľný súbor ${mac ? 'Chrome for Testing' : 'Chrome/Chromium'}`);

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
const TRAFFIC = ORIGIN + '/__surebet_traffic';
const LIST_SEC = 5, QUIET_MS = Math.max(LIST_SEC * 1000, 5000) + 3000;
const now = () => performance.now();
const srv = {pageLoads: 0, boots: [], calls: [], inFlight: 0, maxInFlight: 0, unexpected: 0};
const session = randomUUID(), ingest = randomUUID();
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'tiposcdp-'));
const env = {PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp, PHASE_B_LIVE_EXECUTION: '0', live_enabled: '0', AUTO_RELOGIN: '0'};
const config = path.join(tmp, 'config.json');
let site, api, browser, prog, observer, summary, out = '', failure = '';
const fail = reason => { failure ||= reason; };

// Výnimka v asynchrónnom handleri nesmie obísť finally ani vypísať obsah správy.
async function receive(q, s, handle) {
  s.on('error', () => fail('chyba odpovede atrapy'));
  try {
    const chunks = [];
    for await (const chunk of q) chunks.push(chunk);
    await handle(Buffer.concat(chunks));
  } catch {
    fail('neplatná správa pre lokálnu atrapu');
    s.statusCode = 400;
    s.end();
  }
}
function offer(q, s) {
  if (q.method === 'GET' && q.url === '/favicon.ico') { s.writeHead(404); return s.end(); }
  if (q.method === 'GET' && q.url === '/') {
    srv.pageLoads++; s.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'});
    return s.end('<!doctype html><title>Tipos atrapa</title><body>Tipos atrapa</body>');
  }
  return receive(q, s, async raw => {
    const json = o => { s.writeHead(200, {'Content-Type': 'application/json'}); s.end(JSON.stringify(o)); };
    if (q.method !== 'POST' || (q.url !== INIT && ORIGIN + q.url !== LIST)) {
      srv.unexpected++; fail('nečakaná požiadavka na Tipos'); s.writeHead(404); return s.end();
    }
    const payload = JSON.parse(raw);
    if (q.url === INIT) {
      if (Object.hasOwn(payload, 'Token')) { fail('INIT obsahuje zakázané pole'); s.writeHead(400); return s.end(); }
      srv.boots.push(payload);
      return json({Result: 1, Token: session, ReturnValue: null});
    }
    const {Token, ...body} = payload;
    const call = {body, start: now(), valid: Token === session, accept: q.headers.accept || ''};
    srv.calls.push(call); srv.inFlight++; srv.maxInFlight = Math.max(srv.maxInFlight, srv.inFlight);
    await delay(150);                                                   // súbežné požiadavky by sa prekryli
    srv.inFlight--; call.end = now(); call.endWall = Date.now();
    if (!call.valid || srv.calls.length > 8) return json({Result: 0, Token: null, ReturnValue: null, Type: null});
    json({Result: 1, Token: session, ReturnValue: body.CategoryID === '41' ? VOLLEY : EMPTY, Type: 'x'});
  });
}
const got = {items: [], badToken: 0, blockedAt: 0, lastPlan: 0};
function panel(q, s) {
  if (q.headers['x-ingest-token'] !== ingest) { got.badToken++; s.writeHead(403); return s.end(); }
  return receive(q, s, raw => {
    if (q.url === '/api/ingest-wanted?source=cdp') {
      got.lastPlan = now();
      s.writeHead(200, {'Content-Type': 'application/json'});
      return s.end(JSON.stringify({at: Date.now() / 1000, wanted: {tipos: ['41001']}, hot: {}}));
    }
    if (q.url === '/api/ingest') {
      const batch = JSON.parse(zlib.gunzipSync(raw));
      if (JSON.stringify(batch).includes(session)) fail('únik kľúča relácie');
      got.items.push(...batch.items);
      if (batch.items.some(i => i.url === BLOCKED)) got.blockedAt ||= now();
    }
    s.writeHead(200, {'Content-Type': 'application/json'}); s.end('{"ok":true}');
  });
}

function launch(name, bin, args, options) {
  let child;
  try { child = spawn(bin, args, options); }
  catch { throw new Error(`${name}: proces sa nespustil`); }
  child.on('error', () => fail(`${name}: proces sa nespustil alebo sa nedá ukončiť`));
  child.closed = new Promise(resolve => child.once('close', resolve));
  return child;
}
const alive = child => child.exitCode === null && child.signalCode === null;
function check() {
  if (failure) throw new Error(failure);
  for (const [name, child] of [['Chrome', browser], ['main', prog]]) {
    if (child && !alive(child)) throw new Error(`${name} nečakane skončil (${child.signalCode || child.exitCode})`);
  }
  assert.ok(!observer?.closed, 'spojenie CDP sa prerušilo');
}
async function stop(child) {
  if (!child?.pid) return;
  if (alive(child)) child.kill();
  const force = setTimeout(() => { if (alive(child)) child.kill('SIGKILL'); }, 5000);
  let deadline;
  try {
    // Po exit môžu zdedené rúry zostať otvorené. Na close nečakáme neobmedzene.
    await Promise.race([child.closed, new Promise((_, reject) => {
      deadline = setTimeout(() => reject(new Error('proces alebo rúry sa nezavreli')), alive(child) ? 7000 : 750);
    })]);
  } finally {
    clearTimeout(force); clearTimeout(deadline);
    child.stdout?.destroy(); child.stderr?.destroy();
    if (alive(child)) child.unref();
  }
}
async function closeServer(server) {
  if (!server?.listening) return;
  const closed = once(server, 'close');
  server.close();
  server.closeAllConnections();
  await closed;
}
async function ready() {
  const portFile = path.join(tmp, 'profile', 'DevToolsActivePort');
  const deadline = now() + 15000;
  while (now() < deadline) {
    check();
    try {
      const match = /^([1-9]\d{0,4})\r?\n(\/devtools\/browser\/[\da-f-]{36})\r?\n?$/i.exec(fs.readFileSync(portFile, 'utf8'));
      if (match && Number(match[1]) <= 65535) {
        const host = `127.0.0.1:${match[1]}`;
        const timeout = Math.min(1000, Math.ceil(deadline - now()));
        const r = await fetch(`http://${host}/json/version`, {redirect: 'error', signal: AbortSignal.timeout(timeout)});
        const ws = `ws://${host}${match[2]}`;
        if (r.ok && (await r.json()).webSocketDebuggerUrl === ws) return {port: match[1], ws};
      }
    } catch { /* Chrome ešte zapisuje súbor alebo nespustil HTTP. */ }
    await delay(100);
  }
  throw new Error('Chrome nesprístupnil CDP na loopbacku');
}
try {
  fs.writeFileSync(config, JSON.stringify({synottip: false, tipos_list_sec: LIST_SEC}));
  try {
    execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', tmp + '/k.pem', '-out', tmp + '/c.pem', '-days', '1',
      '-subj', '/CN=tipkurz.etipos.sk'], {stdio: 'ignore', env, timeout: 10000});
  } catch { throw new Error('OpenSSL: vytvorenie testovacieho certifikátu zlyhalo'); }
  site = https.createServer({key: fs.readFileSync(tmp + '/k.pem'), cert: fs.readFileSync(tmp + '/c.pem')}, offer);
  api = http.createServer(panel);
  await Promise.all([site, api].map(s => once(s.listen(0, '127.0.0.1'), 'listening')));
  browser = launch('Chrome', chrome, ['--headless=new', '--no-sandbox', '--disable-gpu', '--remote-debugging-port=0', '--user-data-dir=' + tmp + '/profile',
    ...(mac ? ['--use-mock-keychain'] : ['--password-store=basic']),
    '--host-resolver-rules=MAP tipkurz.etipos.sk 127.0.0.1:' + site.address().port + ', EXCLUDE 127.0.0.1, MAP * ~NOTFOUND', '--ignore-certificate-errors',
    '--no-first-run', '--no-proxy-server', '--disable-background-networking', 'about:blank'], {stdio: 'ignore', env});
  const {port, ws} = await ready();
  observer = await new Session(ws).open(2000);
  // V čistom profile od štartu main očakávame jedinú novú kartu. Aj krátky
  // about:blank pred druhou kontrolou STOP je pokus o opätovné otvorenie.
  let page, seenOrigin = false, closedAt = 0;
  observer.on('Target.targetCreated', ({targetInfo: t}) => {
    if (!prog || t.type !== 'page') return;
    if (page) fail('nová karta po prvom otvorení');
    else page = t.targetId;
  });
  observer.on('Target.targetInfoChanged', ({targetInfo: t}) => {
    if (t.targetId === page && t.url.startsWith(ORIGIN + '/')) seenOrigin = true;
  });
  observer.on('Target.targetDestroyed', ({targetId}) => {
    if (targetId === page) closedAt = now();
  });
  await observer.send('Target.setDiscoverTargets', {discover: true}, 2000);
  prog = launch('main', process.execPath, [path.join(HERE, 'main.mjs')], {cwd: tmp, env: {...env,
    SUREBET_SERVER: 'http://127.0.0.1:' + api.address().port, SUREBET_TOKEN: ingest, SUREBET_SITES: 'tipos',
    SUREBET_CDP_PORT: port, SUREBET_CONFIG: config, SUREBET_DATA_DIR: tmp, SUREBET_STATE: tmp + '/state.json'}});
  prog.stdout.on('data', d => { out += d; }); prog.stderr.on('data', d => { out += d; });
  const deadline = now() + 45000;
  // tiposLoop spí 5 s až po closeOwnTarget. Počkáme aj na plán po tomto okne.
  const stopped = () => seenOrigin && closedAt && got.blockedAt && got.lastPlan >= Math.max(closedAt, got.blockedAt) + QUIET_MS;
  while (!stopped() && now() < deadline) { check(); await delay(100); }
  check();
  assert.ok(stopped(), `chýba STOP, zánik karty alebo ďalší plán (načítaní ${srv.pageLoads}, relácií ${srv.boots.length}, požiadaviek ${srv.calls.length}, položiek ${got.items.length})`);
  const {targetInfos} = await observer.send('Target.getTargets', {}, 2000);
  assert.ok(!targetInfos.some(t => t.targetId === page || t.url.startsWith(ORIGIN)), 'karta sa po STOP zatvorila');
  check();
  await stop(prog);
  assert.ok(prog.exitCode === 0 && !prog.signalCode, 'main neukončil zber riadne');
  await observer.send('Target.getTargets', {}, 2000); // prijaté aj udalosti počas ukončovania
  assert.ok(alive(browser) && !observer.closed, 'Chrome nečakane skončil');
  if (failure) throw new Error(failure);
  const state = fs.readFileSync(tmp + '/tipos-state.json', 'utf8'), denied = fs.readFileSync(tmp + '/denied.json', 'utf8');
  // Pred porovnaním obsahu, aby ani výpis neúspešného porovnania neobsahoval kľúč.
  assert.ok(!(JSON.stringify(got.items) + JSON.stringify(srv) + out + state + denied).includes(session), 'kľúč relácie nesmie opustiť zberač');
  assert.equal(srv.pageLoads, 1);
  assert.deepEqual(srv.boots, [{Version: 'SK-I', LanguageID: 17, AppType: 1, CanGetRightBanner: false}]);
  assert.equal(srv.unexpected, 0, 'len inicializácia a zoznamy');
  assert.equal(srv.calls.length, 9, 'dve úplné kolá a jediné odmietnutie');
  assert.equal(srv.maxInFlight, 1, 'vždy len jedna požiadavka naraz');
  for (const [i, call] of srv.calls.entries()) {
    if (i) {
      const prev = srv.calls[i - 1];
      const delta = call.start - prev.start;
      assert.ok(delta >= 170 && call.start >= prev.end, `tempo najviac 5/s a až po predošlej odpovedi (Δ ${delta.toFixed(1)} ms)`);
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
  assert.ok(got.items.every(i => [LIST, STATE, BLOCKED, TRAFFIC].includes(i.url)), 'žiadne iné adresy');
  assert.equal(got.badToken, 0);
  assert.equal(items(BLOCKED).length, 1);
  const block = items(BLOCKED)[0].data;
  assert.equal(block.status, 'denied');
  assert.ok(block.until >= srv.calls.at(-1).endWall + 1800e3, 'STOP aspoň 30 minút');
  assert.equal(JSON.parse(state).blockedUntil * 1000, block.until);
  assert.equal(JSON.parse(denied).tipos.status, 'denied');
  assert.ok(out.includes('Tipos: HTTP denied'), 'zberač ohlásil odmietnutie');
  // Po 30 s môže prísť aj meranie prenosu. Brána ho spracuje mimo save_capture.
  const traffic = items(TRAFFIC);
  for (const {body, data, captured_at} of traffic) {
    assert.ok(body === null && data?.site === 'tipos' && data.schema === 'surebet-traffic/1' && data.method === 'cdp-network'
      && typeof data.epoch === 'string' && data.epoch.length && [data.since, data.at, captured_at].every(Number.isFinite)
      && data.since <= data.at && data.at <= captured_at && Math.abs(captured_at - Date.now() / 1000) < 120
      && [data.c?.requests, data.c?.rx, data.c?.tx].every(n => Number.isSafeInteger(n) && n > 0), 'neplatná telemetria Tiposu');
  }
  const captures = got.items.filter(i => i.url !== TRAFFIC);
  fs.writeFileSync(tmp + '/items.json', JSON.stringify(captures));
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
  assert.equal(r.saved + traffic.length, got.items.length, 'server prijal každú odoslanú položku');
  assert.equal(r.files, 4, 'štyri zoznamy'); assert.equal(r.state, true); assert.equal(r.blocked, 'denied');
  assert.deepEqual(r.events, [['tipos:41001', 'volleyball', 'Modrí', 'Žltí', start, {
    h2h: {home: [1.75], away: [2.1]}, set1_h2h: {home: [1.8], away: [2.0]}, 'pts_totals_175.5': {under: [1.85], over: [1.95]},
  }]]);
  const quiet = Math.floor(got.lastPlan - Math.max(closedAt, got.blockedAt));
  summary = `${items(LIST).length} zoznamov, ${items(BLOCKED).length} STOP, ${r.events.length} zápas, ${r.saved} uložených položiek, ${traffic.length} telemetrií, plán po ${quiet} ms`;
} finally {
  const tasks = {main: stop(prog), chrome: stop(browser), site: closeServer(site), api: closeServer(api),
    cdp: Promise.resolve().then(() => observer?.close())};
  const cleaned = await Promise.allSettled(Object.values(tasks));
  const failed = Object.keys(tasks).filter((_, i) => cleaned[i].status === 'rejected');
  try { fs.rmSync(tmp, {recursive: true, force: true, maxRetries: 5, retryDelay: 300}); } catch { failed.push('tmp'); }
  if (failed.length) {
    const message = 'neúplné upratanie testu: ' + failed.join(', ');
    console.error(message); // zachovať aj príčinu pôvodného zlyhania
    fail(message);
  }
}
if (failure) throw new Error(failure);
console.log(`tipos e2e: prešlo ✅ (${summary})`);
