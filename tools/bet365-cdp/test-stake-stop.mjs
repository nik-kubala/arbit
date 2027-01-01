// Reálna miestna skúška STOP pre vlastnú kartu Stake (stake-lifecycle.mjs): skutočný Chrome for Testing, stránka
// aj všetky jej požiadavky idú LEN na 127.0.0.1 (žiadna stávkovka, žiadna sieť von; vyhľadávanie hostiteľov je
// ohraničené `MAP * ~NOTFOUND, EXCLUDE localhost`). Životný cyklus NESKÚMA hostiteľa vlastnej karty, preto
// stačí obyčajné http/ws na localhost – bez falošnej DNS, bez certifikátu, bez obchádzania overenia.
//
// NEZÁVISLE počítame požiadavky/WS rámce ešte STOP_WINDOW sekúnd po potvrdenom STOP. Stavy (bežia PARALELNE,
// každý má vlastný Chrome aj server; tie so STOP_WINDOW zdieľajú jeden 180 s interval nečinnosti):
//   1 rozpracovaný fetch  2 požiadavky vo fronte  3 načítavajúca sa stránka  4 otvorený WebSocket
//   5 reštart + cudzia karta prežije + pokus o publikáciu so zastaranou generáciou
//   6 zákaz pred navigáciou (žiadny kontext/karta)  7 zmena generácie 0 → 1 počas behu (odvolanie)
// Nič produkčné sa nemení. Spustenie: node tools/bet365-cdp/test-stake-stop.mjs   (STOP_WINDOW=180)
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import crypto from 'node:crypto';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {Session, Tab, listTabs, closeTab, version} from './cdp.mjs';
import {createStakeLifecycle, createEpisodeClaimer, isServerGeneration, bindGeneration, isStaleGeneration, acceptOddsCapture} from './stake-lifecycle.mjs';

const PW = path.join(os.homedir(), 'Library/Caches/ms-playwright');
const cft = fs.existsSync(PW) ? fs.readdirSync(PW).filter(d => d.startsWith('chromium-')).sort().reverse()
  .flatMap(d => ['chrome-mac-arm64', 'chrome-mac'].map(m => path.join(PW, d, m, 'Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'))) : [];
const chrome = [process.env.CHROME_BIN, ...cft,
  path.join(os.homedir(), '.hermes/tools/chromium-1208/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'),
  '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser'].find(f => f && fs.existsSync(f));
if (!chrome) { console.error('stake-stop: Chrome sa nenašiel – test sa NEPOVAŽUJE za úspešný (nastav CHROME_BIN)'); process.exit(1); }

const WINDOW = Number(process.env.STOP_WINDOW || 180);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const now = () => Date.now() / 1000;
const post = (arr, t) => arr.filter(a => a.at > t).length;
const GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';

const PAGE = `<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,"><title>stake</title><body><script>
for (let i = 0; i < 3; i++) fetch('/lib/inflight?i=' + i).catch(() => {});
window.__q = 0;                                          // koľko požiadaviek z frontu stránka naplánovala
for (let i = 0; i < 20; i++) { window.__q = i + 1; fetch('/lib/queued?i=' + i).catch(() => {}); }
let s = 0; setInterval(() => fetch('/lib/live?s=' + (s++)).catch(() => {}), 150);
const ws = new WebSocket('ws://' + location.host + '/ws');
ws.onopen = () => setInterval(() => { try { ws.send('ping'); } catch (_) {} }, 200);
</script>`;

function makeServer({slow = false} = {}) {
  const seen = [], frames = [], opens = [], reqs = [], conns = [];
  const track = sock => {
    let c = conns.find(x => x.sock === sock);
    if (!c) { c = {sock, url: null, closed: false, ended: false}; conns.push(c);
      sock.on('error', () => {}); sock.on('end', () => { c.ended = true; }); sock.on('close', () => { c.closed = true; }); }
    return c;
  };
  const handler = (q, s) => {
    const at = now(); seen.push({at, path: q.url});
    track(s.socket).url = q.url;
    // Rozpracované AJ „z frontu“ odpovede držíme otvorené (HTTP/1.1): vyčerpá sa fond spojení a zvyšné
    // požiadavky naozaj ČAKAJÚ v prehliadači (nie sú spustené ani dokončené).
    if (q.url.startsWith('/lib/inflight') || q.url.startsWith('/lib/queued')) {
      const rec = {path: q.url, at, aborted: false, done: false}; reqs.push(rec);
      s.writeHead(200, {'Content-Type': 'text/plain'}); s.write('dennik...');
      s.on('close', () => { if (!rec.done) rec.aborted = true; });
      return;
    }
    if (slow && q.url === '/s') { s.writeHead(200, {'Content-Type': 'text/html'}); s.write('<title>loading'); return; }
    s.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'}); s.end(PAGE);
  };
  const onUpg = (q, sock) => {
    const rec = {at: now(), closed: false, closedAt: null}; opens.push(rec);
    track(sock).url = q.url;
    const accept = crypto.createHash('sha1').update(String(q.headers['sec-websocket-key'] || '') + GUID).digest('base64');
    sock.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + '\r\n\r\n');
    const b = {buf: Buffer.alloc(0)};
    sock.on('data', d => { b.buf = Buffer.concat([b.buf, d]);
      for (;;) { const r = parseFrame(b.buf); if (!r) break; b.buf = b.buf.subarray(r.len);
        if (r.op === 1) frames.push({at: now()}); else if (r.op === 8) sock.end(); } });
    sock.on('close', () => { rec.closed = true; rec.closedAt = now(); });
    sock.on('error', () => {});
  };
  return {seen, frames, opens, reqs, conns,
    countKind: k => seen.filter(s => s.path.startsWith(k)).length,
    pendingKind: k => reqs.filter(r => r.path.startsWith(k) && !r.done && !r.aborted).length,
    waitSeen: async (k, timeout = 8000) => { const t = Date.now(); while (!seen.some(s => s.path.startsWith(k)) && Date.now() - t < timeout) await sleep(50); },
    waitOpen: async (timeout = 8000) => { const t = Date.now(); while (!opens.length && Date.now() - t < timeout) await sleep(50); return opens[0] || null; },
    waitFrames: async (n, timeout = 8000) => { const t = Date.now(); while (frames.length < n && Date.now() - t < timeout) await sleep(50); },
    make: () => { const srv = http.createServer(handler); srv.on('upgrade', onUpg); return srv; }};
}
function parseFrame(b) {
  if (b.length < 2) return null;
  const op = b[0] & 0x0f, masked = (b[1] & 0x80) !== 0;
  let len = b[1] & 0x7f, off = 2;
  if (len === 126) { if (b.length < 4) return null; len = b.readUInt16BE(2); off = 4; }
  else if (len === 127) { if (b.length < 10) return null; len = Number(b.readBigUInt64BE(2)); off = 10; }
  const maskEnd = off + (masked ? 4 : 0);
  if (b.length < maskEnd + len) return null;
  return {op, len: maskEnd + len};
}

async function startChrome(tmp) {
  const profile = fs.mkdtempSync(path.join(tmp, 'prof-'));
  const proc = spawn(chrome, ['--headless=new', '--no-sandbox', '--disable-gpu', '--remote-debugging-port=0',
    ...(process.platform === 'darwin' ? ['--use-mock-keychain'] : []),
    '--user-data-dir=' + profile, '--no-first-run', '--no-default-browser-check', '--no-proxy-server',
    // Bezpečnostná poistka: okrem localhostu Chrome nič nerozrieši – žiadny únik na internet.
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1',
    '--disable-background-networking', 'about:blank'], {stdio: 'ignore'});
  const portFile = path.join(profile, 'DevToolsActivePort');
  for (let i = 0; i < 300 && !(fs.existsSync(portFile) && fs.readFileSync(portFile, 'utf8').split('\n').length >= 2); i++) await sleep(100);
  return {proc, profile, base: 'http://127.0.0.1:' + fs.readFileSync(portFile, 'utf8').split('\n')[0]};
}

// Mini server CAS registrácie epizód podľa kontraktu brány: previous+claim -> grant; revoke-token
// posunie hlavu bez udelenia; claimed = hlava nesie uložený grant. Skúška tak prechádza skutočnou
// generačnou mechanikou (bootstrap, replay, odvolanie), nie atrubutovaným číslom.
function makeEpisodeSrv() {
  const srv = {head: 0, entry: true, grant: null};
  srv.cas = async (previous, claim) => {
    const headClaimed = !!(srv.grant && srv.grant.generation === srv.head);
    if (headClaimed && srv.grant.generation === previous + 1 && srv.grant.claim === claim)
      return {kind: 'ok', generation: srv.head, advanced: false};
    if (srv.head !== previous) return {kind: 'conflict', generation: srv.head, claimed: headClaimed};
    if (String(claim).startsWith('revoke:')) {
      // revokácia prejde len od vlastníka grantu hlavy (token nesie grant, ktorý odvoláva)
      if (!(headClaimed && srv.grant.claim === String(claim).slice('revoke:'.length)))
        return {kind: 'conflict', generation: srv.head, claimed: headClaimed};
    } else {
      if (headClaimed)                                  // bootstrap proti živému grantu = krádež: odmietnutá
        return {kind: 'conflict', generation: srv.head, claimed: true};
      if (!srv.entry)                                   // virgin/strata inicializácie: fail closed
        return {kind: 'conflict', generation: srv.head, claimed: false, error: 'inconsistent'};
    }
    srv.head = previous + 1;
    srv.grant = String(claim).startsWith('revoke:') ? null : {generation: srv.head, claim};
    return {kind: 'ok', generation: srv.head, advanced: true};
  };
  // operátorov re-enable: posun hlavy bez grantu (žiadny producent)
  srv.bump = () => { srv.head += 1; srv.grant = null; };
  // Vytlačenie cez živý CAS je krádežou vylúčené – reálny pôvod cudzieho grantu je import/migrácia
  // stavu (legacy producent alebo obnovená hlava). Simulované priamo stavom, nie ukradnutým CASom.
  srv.forceForeign = () => {
    srv.head += 1;
    srv.grant = {generation: srv.head, claim: 'uuid-cudzi-0000-4000-8000-000000000000'};
  };
  return srv;
}

function makeLifecycle(base, tmp, ctl) {
  // registrátor epizódy nad zdieľaným mini serverom; záznam epizódy žije v state.json ako v produkcii
  const eps = createEpisodeClaimer({
    now,
    casPost: (previous, claim) => ctl.server.cas(previous, claim),
    randomToken: () => crypto.randomUUID(),
    planned: () => ctl.gen,
    readRecord: () => {
      try { return JSON.parse(fs.readFileSync(tmp + '/state.json', 'utf8')).stake_episode || null; } catch (_) { return null; }
    },
    writeRecord: async rec => {
      let st = {};
      try { st = JSON.parse(fs.readFileSync(tmp + '/state.json', 'utf8')) || {}; } catch (_) {}
      if (rec === null) delete st.stake_episode; else st.stake_episode = rec;
      fs.writeFileSync(tmp + '/state.json', JSON.stringify(st));
    }});
  return createStakeLifecycle({
    base, say: () => {}, now,
    listTabs: b => listTabs(b),
    closeTab: (b, id) => closeTab(b, id),
    openBrowserSession: async () => new Session((await version(base)).webSocketDebuggerUrl).open(),
    openTabSession: async info => new Session(info.webSocketDebuggerUrl).open(),
    readState: () => { try { return JSON.parse(fs.readFileSync(tmp + '/state.json', 'utf8')) || {}; } catch (_) { return {}; } },
    writeState: patch => fs.writeFileSync(tmp + '/state.json', JSON.stringify(patch)),
    resolveProxy: () => ({enabled: false, error: null, effectiveRoute: 'direct'}),
    isOff: () => ctl.off,
    access: () => ({blocked: ctl.blocked || null}),
    serverGen: () => (isServerGeneration(ctl.gen) ? ctl.gen : null),   // generácia hlavy z plánu (0 je platná)
    serverClaimed: () => !!(ctl.server.grant && ctl.server.grant.generation === ctl.server.head),
    claimEpisode: eps.claimEpisode,
    revokeEpisode: eps.revokeEpisode,
    forfeitEpisode: eps.forfeitEpisode,
    makeTab: async s => { const tab = new Tab(s); await tab.prepare(); return tab; },
  });
}

// jedna skúška: vlastný Chrome a server; `run` vykoná STOP a meranie
async function attempt({name, slow, run}) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'stake-stop-'));
  const w = makeServer({slow});
  const srv = w.make();
  await new Promise(r => srv.listen(0, '127.0.0.1', r));
  const port = srv.address().port;
  const ctl = {off: false, blocked: null, server: makeEpisodeSrv(), gen: 0};
  Object.defineProperty(ctl, 'gen', {get() { return this.server.head; }, set(v) { this.server.head = v; }});
  const {proc, base} = await startChrome(tmp);
  const lc = makeLifecycle(base, tmp, ctl);
  const out = {name};
  const url = 'http://127.0.0.1:' + port + '/' + (slow ? 's' : '');
  try {
    const lease = await lc.open();
    out.generation = lc.generation; out.serverGen = lease.serverGen;
    assert.equal(await lease.tab.navigate(url, () => ctl.off || !!ctl.blocked), true, 'karta sa otvorí');
    // dôkaz, že požiadavky/WS naozaj začali PRED STOP (STOP sa nesmie opierať o spánok bez overenia)
    if (slow) await w.waitSeen('/s');
    else { await w.waitSeen('/lib/'); await w.waitOpen(); }
    await run({w, ctl, base, lease, out, lc, url});
    return out;
  } finally {
    try { await lc.shutdown(); } catch (_) {}
    srv.close();
    for (const c of w.conns) c.sock.destroy();
    const exited = new Promise(r => proc.once('exit', r));
    proc.kill();
    await Promise.race([exited, sleep(5000)]);
    try { fs.rmSync(tmp, {recursive: true, force: true}); } catch (_) {}
  }
}

// nečinnosť po STOP: v priebehu `window` sekúnd žiadna nová požiadavka, rámec ani WS
async function idle(w, stopAt, window = WINDOW) {
  const t0 = now();
  while (now() - t0 < window) await sleep(1000);
  return {seconds: Math.round(now() - t0), requests: post(w.seen, stopAt), frames: post(w.frames, stopAt), newWs: post(w.opens, stopAt)};
}
const checkIdle = (r, label) => {
  assert.equal(r.requests, 0, label + ': po STOP nesmie prísť HTTP požiadavka (' + r.requests + ')');
  assert.equal(r.frames, 0, label + ': po STOP nesmie prísť WS rámec (' + r.frames + ')');
  assert.equal(r.newWs, 0, label + ': po STOP nesmie vzniknúť nové WS (' + r.newWs + ')');
};

const cases = [];

// 1. rozpracovaný fetch: STOP počas visiacej odpovede; po STOP úplná nečinnosť, visiaca odpoveď zomrie
cases.push(() => attempt({name: 'inflight', run: async ({w, lc, out}) => {
  out.pendingBefore = w.pendingKind('/lib/inflight');
  const t = now();
  await lc.close('stop-test', {revoke: true});
  out.stopAt = now(); out.stopProof = lc.stopProof; out.phase = lc.phase; out.status = lc.status;
  out.stoppedWithin = Math.round((out.stopAt - t) * 1000);
  out.idle = await idle(w, out.stopAt);
  out.abortedInflight = w.reqs.filter(r => r.path.startsWith('/lib/inflight') && r.aborted).length;
  assert.equal(lc.stopProof.outcome, 'closed', 'STOP musí byť potvrdené zavretie (target AJ kontext)');
  assert.equal(lc.status, 'closed');
  assert.ok(out.pendingBefore >= 1, 'aspoň jedna požiadavka bola rozpracovaná');
  checkIdle(out.idle, 'inflight');
  assert.ok(out.abortedInflight >= 1, 'rozpracovaná odpoveď musí zomrieť so zavretím karty');
}}));

// 2. požiadavky vo fronte: server DRŽÍ spojenia, požiadavky naozaj čakajú (spustené < naplánované); po STOP nič
cases.push(() => attempt({name: 'queued', run: async ({w, lease, lc, out}) => {
  const scheduled = Number(await lease.tab.evaluate('window.__q'));   // koľko požiadaviek stránka naplánovala
  const started = w.countKind('/lib/queued');                          // koľko server naozaj SPUSTIL
  out.scheduled = scheduled; out.started = started; out.pendingQueued = w.pendingKind('/lib/queued');
  assert.ok(Number.isFinite(scheduled) && scheduled >= 10, 'stránka naplánovala frontu (' + scheduled + ')');
  assert.ok(started >= 1, 'server aspoň jednu požiadavku z frontu spustil');
  assert.ok(started < scheduled, 'niektoré požiadavky NAOZAJ čakajú (spustené ' + started + ' < naplánované ' + scheduled + ')');
  assert.ok(out.pendingQueued >= 1, 'aspoň jedna spustená požiadavka z frontu je nedokončená (držaná)');
  await lc.close('stop-test', {revoke: true});
  out.stopAt = now(); out.stopProof = lc.stopProof;
  out.idle = await idle(w, out.stopAt);
  assert.equal(lc.stopProof.outcome, 'closed', 'STOP musí byť potvrdené zavretie');
  checkIdle(out.idle, 'queued');
  assert.equal(w.countKind('/lib/queued'), started, 'po STOP sa z frontu už nespustila ani jedna požiadavka');
}}));

// 3. načítavajúca sa stránka: STOP počas visiaceho načítania; STOP prejde a spojenie so serverom zomrie
cases.push(() => attempt({name: 'loading', slow: true, run: async ({w, lc, out}) => {
  const t = now();
  await lc.close('stop-test', {revoke: true});
  out.stopAt = now(); out.stopProof = lc.stopProof;
  out.stoppedWithin = Math.round((out.stopAt - t) * 1000);
  out.idle = await idle(w, out.stopAt);
  const dead = () => w.conns.filter(c => c.url === '/s' && (c.closed || c.ended || c.sock.destroyed));
  for (let i = 0; i < 100 && !dead().length; i++) await sleep(100);
  out.deadLoadingConn = dead().length;
  assert.equal(lc.stopProof.outcome, 'closed', 'STOP počas načítavania musí byť potvrdené zavretie');
  assert.ok(out.deadLoadingConn >= 1, 'visiace načítavajúce spojenie sa po STOP musí ukončiť');
  checkIdle(out.idle, 'loading');
}}));

// 4. otvorený WebSocket: over RÁMCE PRED STOP, potom WS zomrie (server vidí close) a nič ďalšie
cases.push(() => attempt({name: 'ws', run: async ({w, lc, out}) => {
  await w.waitFrames(1, 8000);
  out.framesBefore = w.frames.length;
  assert.ok(out.framesBefore >= 1, 'pred STOP museli dôjsť WS rámce (skúška má zmysel len tak)');
  const ws0 = w.opens[0];
  await lc.close('stop-test', {revoke: true});
  out.stopAt = now(); out.stopProof = lc.stopProof;
  out.idle = await idle(w, out.stopAt);
  out.wsClosed = ws0.closed;
  assert.equal(lc.stopProof.outcome, 'closed');
  assert.ok(ws0.closed, 'server musí vidieť, že WS sa zavrel s kartou');
  checkIdle(out.idle, 'ws');
}}));

// 5. reštart po odvolaní: hlava posunutá vlastným revoke je NEUDELENÁ – znovuotvorenie je legitímna
// obnova pod NOVOU generáciou (nikdy replay mŕtvej); CUDZIA karta prežije; zastarané zachytenie je fence-ované
cases.push(() => attempt({name: 'restart', run: async ({w, ctl, base, lc, out}) => {
  const o = await fetch(base + '/json/new?' + encodeURIComponent('about:blank'), {method: 'PUT'}).then(r => r.json());
  out.otherTabId = o.id;
  const genBefore = lc.generation;
  const genServed = lc.lease().serverGen;                         // udelený grant (1)
  const oldCapture = {url: 'https://stake.com/_api/graphql', captured_at: 1};
  bindGeneration(oldCapture, genServed);                          // zachytené pod generáciou grantu
  await lc.close('stop-test', {revoke: true});
  out.stopAt = now(); out.revokedAt = lc.revokedAt; out.stopProof = lc.stopProof;
  out.idle = await idle(w, out.stopAt);
  out.otherSurvived = (await listTabs(base)).some(t => t.id === o.id);
  // revoke posunul hlavu brány: stará generácia je trvalo mŕtva, hlava je ale neudelená (nie cudzia) –
  // znovuotvorenie je legitímna obnova bootstrapom pod číslom vyšším, NIKDY nie starým grantom.
  const lease2 = await lc.open();
  out.generationAfter = lc.generation; out.serverGenAfter = lease2.serverGen;
  assert.ok(lease2.serverGen > genServed, 'reštart zaregistruje NOVÚ generáciu, nikdy nie odvolanú');
  // Pokus o publikáciu STARÉHO zachytenia pod NOVOU generáciou: nesmie sa preznačiť a je zastarané.
  out.rebind = bindGeneration(oldCapture, lease2.serverGen);
  out.oldStale = isStaleGeneration(oldCapture, lease2.serverGen);
  const fresh = {url: 'https://stake.com/_api/graphql?y', captured_at: out.revokedAt + 1};
  bindGeneration(fresh, lease2.serverGen);
  out.newFresh = !isStaleGeneration(fresh, lease2.serverGen);
  assert.ok(lc.generation > genBefore, 'reštart otvorí NOVÚ generáciu');
  assert.ok(out.otherSurvived, 'cudzia karta používateľa nesmie zmiznúť');
  assert.ok(!out.rebind, 'staré zachytenie sa NEPREZNAČÍ na novú generáciu');
  assert.ok(out.oldStale, 'publikácia starého zachytenia pod novou generáciou sa zamietne');
  assert.ok(out.newFresh, 'nové zachytenie patrí novej generácii');
}}));

// 6. zákaz pred navigáciou: so zákazom sa NEVYTVORÍ kontext ani nová karta
cases.push(() => attempt({name: 'disabled', run: async ({w, ctl, base, lc, out}) => {
  await lc.close('pre-disabled', {revoke: true});
  const before = (await listTabs(base)).length;
  ctl.blocked = 'central_disabled';
  await assert.rejects(() => lc.open(), /central_disabled/, 'so zákazom sa nová karta neotvorí (pred kontextom)');
  out.tabsUnchanged = (await listTabs(base)).length === before;
  out.stopAt = now(); out.idle = await idle(w, out.stopAt);
  assert.ok(out.tabsUnchanged, 'so zákazom sa nesmie vytvoriť žiadny target');
  checkIdle(out.idle, 'disabled');
}}));

// 7. vytlačenie počas behu: cudzí producent vyhrá hlavu – karta sa potvrdene zavrie BEZ revoke CAS
// (nie je čo odvolávať) a znovuotvorenie proti živej cudzej epizóde sa neukradne
cases.push(() => attempt({name: 'genchange', run: async ({w, ctl, lc, out}) => {
  assert.equal(lc.lease().serverGen, 1);
  const headBefore = ctl.server.head;
  ctl.server.forceForeign();                                     // cudzí grant v stave (import/migrácia): vyššia udelená hlava
  assert.equal(ctl.server.head, headBefore + 1);
  const callsBefore = ctl.server.grant;
  await lc.enforce();
  out.stopAt = now(); out.stopProof = lc.stopProof; out.revokedServerGen = lc.revokedServerGen;
  out.idle = await idle(w, out.stopAt);
  assert.equal(lc.stopProof.outcome, 'closed', 'vytlačenie musí kartu potvrdene zavrieť');
  assert.equal(lc.revokedServerGen, 1, 'zapamätá si odvolanú generáciu servera');
  assert.equal(lc.revokedAt, 0, 'vytlačenie NIE je revoke – hlava už patrí víťazovi');
  checkIdle(out.idle, 'genchange');
  await assert.rejects(() => lc.open(), /vlastní iný producent|trvalý dôkaz|vytlač/i, 'cudzia živá hlava sa neukradne');
  assert.equal(ctl.server.grant && ctl.server.grant.claim, callsBefore.claim, 'grant víťaza je nedotknutý');
  await lc.close('stop-test', {revoke: false}).catch(() => {});
}}));

// 8. recyklácia: nový lease s ROVNAKOU serverovou generáciou; kurz zo STARÉHO lease objektu sa NEPRIJME
cases.push(() => attempt({name: 'recycle-provenance', run: async ({lc, w, out}) => {
  const A = lc.lease();
  const genA = A.serverGen;
  await lc.close('recycle', {revoke: false});          // recyklácia (nie zákaz) – dáta zostávajú platné
  const B = await lc.open();
  assert.notEqual(A, B, 'nový lease je iný objekt');
  const itemA = {url: 'https://stake.com/_api/graphql', captured_at: 1};
  const rA = acceptOddsCapture(itemA, {capturedLease: A, currentLease: lc.lease(), phase: lc.phase, currentGen: genA});
  const itemB = {url: 'https://stake.com/_api/graphql', captured_at: 2};
  const rB = acceptOddsCapture(itemB, {capturedLease: B, currentLease: lc.lease(), phase: lc.phase, currentGen: B.serverGen});
  out.genA = genA; out.genB = B.serverGen;
  out.staleRejected = !rA.ok && rA.reason === 'lease';
  out.freshAccepted = rB.ok;
  assert.equal(A.serverGen, B.serverGen, 'recyklácia ponecháva rovnakú serverovú generáciu');
  assert.ok(out.staleRejected, 'kurz zo STARÉHO lease objektu sa neprijme AJ pri rovnakej generácii');
  assert.ok(out.freshAccepted, 'kurz z AKTUÁLNEHO lease objektu sa prijme');
  assert.equal(itemA.generation, undefined, 'odmietnutý kurz sa nevyznačí');
  await lc.close('stop-test', {revoke: true});
  out.stopAt = now(); out.stopProof = lc.stopProof;
  assert.equal(out.stopProof.outcome, 'closed');
  out.idle = await idle(w, out.stopAt);
  checkIdle(out.idle, 'recycle-provenance');
}}));

// spusti všetky stavy PARALELNE (spoločný 180 s interval nečinnosti); zberaj všetky výsledky aj chyby
const settled = await Promise.all(cases.map(fn => fn().then(r => r, e => ({name: '?', error: String(e && e.message || e)}))));
const results = settled, failed = results.filter(r => r.error);

const summary = {
  window_seconds: WINDOW,
  cases: results.map(r => r.error
    ? {case: r.name, error: r.error}
    : {case: r.name, stop_outcome: r.stopProof?.outcome, phase: r.phase, idle_requests: r.idle?.requests,
       idle_ws_frames: r.idle?.frames, secs: r.idle?.seconds}),
  inflight_aborted: results[0]?.abortedInflight,
  ws_frames_before: results[3]?.framesBefore, ws_closed: results[3]?.wsClosed,
  loading_conn_dead: results[2]?.deadLoadingConn,
  other_tab_survived: results[4]?.otherSurvived,
  restart_generation: [results[4]?.generation, results[4]?.generationAfter],
  stale_publish_rejected: results[4]?.oldStale, rebind_blocked: results[4]?.rebind === false,
  recycle_stale_rejected: results[7]?.staleRejected, recycle_fresh_accepted: results[7]?.freshAccepted,
};
const outFile = process.env.STAKE_STOP_OUT || path.join(os.tmpdir(), 'stake-stop-result.json');
try { fs.writeFileSync(outFile, JSON.stringify(summary, null, 1)); } catch (_) {}
console.log(JSON.stringify(summary, null, 1));
console.log('artefakt: ' + outFile);
if (failed.length) { for (const f of failed) console.error('FAIL ' + f.name + ': ' + f.error); process.exit(1); }
assert.ok(results.every(r => !r.idle || (r.idle.requests === 0 && r.idle.frames === 0 && r.idle.newWs === 0)), 'žiadna aktivita po STOP');
console.log('stake-stop: všetky stavy prešli ✅ (STOP preukázaný ' + WINDOW + ' s nečinnosti)');
process.exit(0);
