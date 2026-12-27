// Testy životného cyklu Stake karty a epizodického CAS klienta bez Chrome a bez siete: atrapa CDP
// simuluje ciele, kontexty a zlyhania; atrapa brány simuluje serverové CAS (previous+claim -> grant).
// Pokrýva vypnutie, nezaručený STOP, startup cleanup, zmenu trasy, fencing publikácie, registráciu
// epizód (pokračovanie vs posun), trvalé odvolanie, vytlačenie a legitímnu obnovu.
import assert from 'node:assert/strict';
import {TargetResources} from './target-resources.mjs';
import {createStakeLifecycle, isStakeOddsItem, STAKE_HOST_RE, isServerGeneration, bindGeneration,
        isStaleGeneration, acceptOddsCapture, createEpisodeClaimer} from './stake-lifecycle.mjs';

// --- atrapa CDP sveta: ciele (karty), browser kontexty, zlyhania podľa nastavenia
function world() {
  const w = {tabs: [], contexts: [], browserSessions: [], failClose: 0, failDispose: 0, disposeSwallow: false, badContexts: false, nextId: 1, log: []};
  const killTab = id => {
    const i = w.tabs.findIndex(t => t.id === id);
    if (i < 0) throw new Error('target not found');
    const [t] = w.tabs.splice(i, 1);
    for (const s of t.sessions) { s.closed = true; for (const r of s.waiters.splice(0)) r(new Error('Karta bola zatvorená')); }
    return t;
  };
  w.listTabs = async () => w.tabs.map(t => ({id: t.id, url: t.url, type: 'page', webSocketDebuggerUrl: 'ws://t/' + t.id}));
  w.closeTab = async (_base, id) => {
    if (w.failClose > 0) { w.failClose--; throw new Error('HTTP 500'); }
    killTab(id);
  };
  w.openBrowserSession = async () => {
    const bs = {closed: false, sends: [], waiters: []};
    bs.send = async (method, params = {}) => {
      bs.sends.push(method);
      if (method === 'Target.createBrowserContext') {
        const ctx = {id: 'ctx' + w.nextId++, ...params, targets: []};
        w.contexts.push(ctx);
        return {browserContextId: ctx.id};
      }
      if (method === 'Target.createTarget') {
        const t = {id: 'T' + w.nextId++, url: params.url || 'about:blank', sessions: [], waiters: [], ctx: params.browserContextId || null};
        w.tabs.push(t);
        const ctx = w.contexts.find(c => c.id === t.ctx);
        if (ctx) ctx.targets.push(t.id);
        return {targetId: t.id};
      }
      if (method === 'Target.closeTarget') {
        if (bs.failClose > 0) { bs.failClose--; throw new Error('close failed'); }
        killTab(params.targetId);
        return {};
      }
      if (method === 'Target.disposeBrowserContext') {
        const drop = () => { const i = w.contexts.findIndex(c => c.id === params.browserContextId); if (i >= 0) w.contexts.splice(i, 1); };
        if (bs.failDispose > 0) { bs.failDispose--; throw new Error('dispose failed'); }
        if (w.failDispose > 0) {
          w.failDispose--;
          if (w.disposeSwallow) drop();        // kontext naozaj zmizol, len odpoveď „chýbala“ → overenie na novej relácii to potvrdí
          throw new Error('dispose failed');
        }
        drop();
        return {};
      }
      if (method === 'Target.getBrowserContexts') {
        if (w.badContexts) return {};                       // chýbajúce pole = odpoveď nedokazuje zánik
        return {browserContextIds: w.contexts.map(c => c.id)};
      }
      return {};
    };
    bs.close = () => { bs.closed = true; };
    w.browserSessions.push(bs);
    return bs;
  };
  w.openTabSession = async tabInfo => {
    const t = w.tabs.find(x => x.id === tabInfo.id);
    if (!t) throw new Error('Spojenie s kartou zlyhalo');
    const s = {closed: false, waiters: [], sends: []};
    s.send = async method => { s.sends.push(method); return {}; };
    s.close = () => { s.closed = true; };
    s.on = () => {};
    t.sessions.push(s);
    return s;
  };
  return w;
}

// --- atrapa serverového CAS brány: verná replika pravidiel (advanced/replayed/conflict) aj so zlyhaniami.
// server.head = aktuálna generácia; server.grant = {generation, claim} udeleného grantu (alebo null).
// Mini server CAS podľa kontraktu brány: entry=true zodpovedá explicitnej inicializácii operátorom
// (sites enable zapíše 0); virgin server (entry=false) je stratený/malformed stav – CAS odmietne.
// Bootstrap nikdy neposunie hlavu nesúcu cudzí živý grant (krádež); revokácia je viazaná na grant token.
function episodeServer() {
  const server = {head: 0, entry: true, grant: null, calls: [], failNext: 0, applyThenFail: 0};
  server.post = async (previous, claim) => {
    if (server.failNext > 0) { server.failNext--; throw new Error('network down'); }
    const decide = () => {
      const headClaimed = !!(server.grant && server.grant.generation === server.head);
      if (headClaimed && server.grant.generation === previous + 1 && server.grant.claim === claim)
        return {kind: 'ok', generation: server.head, advanced: false};       // replayed vlastníkom
      if (server.head !== previous)
        return {kind: 'conflict', generation: server.head, claimed: headClaimed};
      if (String(claim).startsWith('revoke:')) {
        // revokácia prejde len od vlastníka grantu hlavy (token nesie grant, ktorý odvoláva)
        if (!(headClaimed && server.grant.claim === String(claim).slice('revoke:'.length)))
          return {kind: 'conflict', generation: server.head, claimed: headClaimed};
      } else {
        if (headClaimed)                                  // bootstrap proti živému grantu = krádež
          return {kind: 'conflict', generation: server.head, claimed: true};
        if (!server.entry)                                // virgin/strata inicializácie: fail closed
          return {kind: 'conflict', generation: server.head, claimed: false, error: 'inconsistent'};
      }
      server.head = previous + 1;
      server.grant = String(claim).startsWith('revoke:') ? null : {generation: server.head, claim};
      return {kind: 'ok', generation: server.head, advanced: true};
    };
    const out = decide();
    server.calls.push({previous, claim, head: server.head, out: out.kind + (out.advanced ? '/adv' : '')});
    if (server.applyThenFail > 0 && out.kind === 'ok' && out.advanced) {
      server.applyThenFail--;                        // zápis sa uplatnil, ale odpoveď sa stratila
      throw new Error('response lost');
    }
    return out;
  };
  return server;
}

// Záznam epizódy v pamäti (ako state.json): readRecord/writeRecord pre createEpisodeClaimer.
function episodeStore() {
  const store = {rec: null, writes: []};
  store.read = () => store.rec ? JSON.parse(JSON.stringify(store.rec)) : null;
  store.write = async rec => { store.rec = rec ? JSON.parse(JSON.stringify(rec)) : null; store.writes.push(store.rec && store.rec.kind || null); };
  return store;
}

// Epizodický klient nad atrapaným serverom; planned() číta hlavu servera (čerstvý plán).
function claimerFor(server, store, over = {}) {
  let n = 0;
  return createEpisodeClaimer({
    casPost: server.post,
    randomToken: () => 'uuid-' + (++n) + '-0000-4000-8000-000000000000',
    planned: () => server.head,
    readRecord: store.read,
    writeRecord: store.write,
    now: () => 1000,
    ...over,
  });
}

function deps(w, over = {}) {
  const state = {tabs: {}, routes: {}};
  return {
    base: 'http://127.0.0.1:9222',
    say: (...a) => w.log.push(a.join(' ')),
    now: () => 1000,
    listTabs: w.listTabs,
    closeTab: w.closeTab,
    openBrowserSession: w.openBrowserSession,
    openTabSession: w.openTabSession,
    readState: () => JSON.parse(JSON.stringify(state)),
    writeState: st => { Object.keys(state).forEach(k => delete state[k]); Object.assign(state, st); },
    resolveProxy: () => ({enabled: false, error: null, effectiveRoute: 'direct'}),
    isOff: () => false,
    serverGen: () => 1,                              // čerstvý plán brány (detekcia vytlačenia), sedí s grantom 1
    claimEpisode: async () => ({generation: 1, continued: false}),   // CAS grant; testy CASu ho prebijú skutočným klientom
    revokeEpisode: async () => ({revoked: true}),
    forfeitEpisode: async () => {},
    _state: state,
    ...over,
  };
}

// Odpojenie môže predbehnúť STOP. V oboch prípadoch musí časovač uvoľniť aj reláciu a CPU vzorku.
for (const disconnect of [true, false]) {
  const lc = createStakeLifecycle(deps(world()));
  const {session} = await lc.open();
  session.send = async () => ({metrics: [
    {name: 'Timestamp', value: 10}, {name: 'ThreadTime', value: 1}, {name: 'JSHeapUsedSize', value: 2048},
  ]});
  const sampler = new TargetResources();
  let last;
  const tick = () => lc.sampleResources(sampler, m => { last = m; });
  await tick();
  assert.equal(last.js_heap_bytes, 2048);
  assert.ok(sampler.previous);
  if (disconnect) {
    session.close();
    assert.equal(lc.phase, 'running');
  } else await lc.close('disabled');
  assert.equal(lc.resourceSession(), null);
  await tick();
  assert.equal(last, null);
  assert.equal(sampler.session, null);
  assert.equal(sampler.previous, null);
  if (disconnect) await lc.close('disabled');
  assert.equal(lc.stopProof.route, 'direct');
}

// Ani oneskorená chyba merania starej karty nesmie vymazať výsledok novej karty.
for (const fail of [true, false]) {
  const lc = createStakeLifecycle(deps(world()));
  const {session} = await lc.open();
  let finish, last;
  const pending = new Promise((resolve, reject) => {
    finish = () => fail ? reject(new Error('sample failed')) : resolve({js_heap_bytes: 1024});
  });
  const sampler = {sample: s => s === session ? pending : Promise.resolve({js_heap_bytes: 4096})};
  const tick = () => lc.sampleResources(sampler, m => { last = m; });
  const old = tick();
  await lc.close('recycle');
  await lc.open();
  await tick();
  assert.equal(last.js_heap_bytes, 4096);
  finish();
  await old;
  assert.equal(last?.js_heap_bytes, 4096);
  await lc.shutdown();
}

// Čiastočný lease drží kontext na upratanie; časovač nemá reláciu na meranie.
{
  const w = world();
  w.failDispose = 1;
  const lc = createStakeLifecycle(deps(w, {
    openBrowserSession: async () => {
      const bs = await w.openBrowserSession();
      const send = bs.send;
      bs.send = async (method, params) => {
        if (method === 'Target.createTarget') throw new Error('create failed');
        return send(method, params);
      };
      return bs;
    },
  }));
  await assert.rejects(() => lc.open(), /create failed/);
  assert.equal(lc.phase, 'incomplete');
  await lc.enforce();
  assert.equal(lc.phase, 'stopped');
  assert.equal(w.contexts.length, 0);
  assert.ok(!w.browserSessions[0].sends.includes('Target.closeTarget'), 'bez ID nezatváraj target');
}

{
  const w = world();
  w.failDispose = 1;
  const lc = createStakeLifecycle(deps(w, {
    openTabSession: async () => { throw new Error('attach failed'); },
  }));
  await assert.rejects(() => lc.open(), /attach failed/);
  assert.equal(lc.phase, 'incomplete');
  assert.equal(lc.lease().session, null);
  assert.equal(lc.resourceSession(), null);
  await assert.rejects(() => lc.open(), /nezaručen/);
  await lc.enforce();
  assert.equal(lc.resourceSession(), null);
  assert.equal(lc.phase, 'stopped');
  assert.equal(w.contexts.length, 0);
}

// Po pripojení môže zlyhať príprava karty. Udalosť odpojenia relácie ešte neprišla.
for (const retry of [false, true]) {
  const w = world();
  if (retry) w.failClose = w.failDispose = 1;
  const session = {closed: false, close() { this.closed = true; }};
  const lc = createStakeLifecycle(deps(w, {
    openTabSession: async () => session,
    makeTab: async () => { throw new Error('prepare failed'); },
  }));
  await assert.rejects(() => lc.open(), /prepare failed/);
  if (retry) {
    assert.equal(lc.phase, 'incomplete');
    assert.equal(lc.stopProof.route, null);
    assert.equal(lc.resourceSession(), null);
    assert.equal(session.closed, false);
    assert.equal(w.browserSessions[0].closed, false);
    await assert.rejects(() => lc.open(), /nezaručen/);
    await lc.enforce();
    assert.equal(lc.phase, 'stopped');
    assert.equal(lc.stopProof.route, null);
  }
  assert.equal(lc.lease(), null);
  assert.equal(w.tabs.length, 0);
  assert.equal(w.contexts.length, 0);
  assert.ok(w.browserSessions.every(s => s.closed));
  assert.ok(session.closed, 'po potvrdení zániku kontextu zavri aj reláciu nepripravenej karty');
}

// STOP a zmena trasy smú zverejniť len režim – ani chyby CDP nemajú byť súčasťou hlásenia.
{
  const w = world();
  let route = 'private-first';
  const lc = createStakeLifecycle(deps(w, {
    resolveProxy: () => ({enabled: true, effectiveRoute: route, chromeProxyServer: route}),
    closeTab: async () => { throw new Error('private-fallback'); },
  }));
  const lease = await lc.open();
  assert.ok(lc.resourceSession() === lease.session);
  const send = lease.browserSession.send;
  lease.browserSession.send = async (method, params) => {
    if (method === 'Target.closeTarget') throw new Error('private-close');
    return send(method, params);
  };
  w.failDispose = 1;
  let failure;
  try { await lc.close('disabled'); } catch (e) { failure = e; }
  assert.ok(failure);
  assert.equal(lc.stopProof.outcome, 'uncertain');
  assert.equal(lc.resourceSession(), null);
  const clean = () => !JSON.stringify([w.log, lc.lastError, lc.stopProof, failure.message]).includes('private-');
  assert.ok(clean(), 'neistý STOP nesmie zverejniť trasu ani text výnimky');
  assert.equal(lc.stopProof.route, 'proxy');
  lease.browserSession.send = send;
  await lc.enforce();
  assert.equal(lc.stopProof.outcome, 'closed');
  assert.equal(lc.stopProof.route, 'proxy');
  await lc.open();
  route = 'private-second';
  await lc.enforce();
  assert.equal(lc.phase, 'stopped');
  assert.ok(clean(), 'zmena trasy nesmie zverejniť žiadnu z adries');
}

// 1. otvorenie vždy vytvorí izolovaný kontext s disposeOnDetach aj bez proxy (direct trasa); grant je z CAS
{
  const w = world();
  let claimed = 0;
  const lc = createStakeLifecycle(deps(w, {claimEpisode: async () => { claimed++; return {generation: 1, continued: false}; }}));
  const lease = await lc.open();
  assert.equal(claimed, 1, 'grant sa vyziada CASom pred otvorením');
  assert.equal(w.contexts.length, 1, 'aj direct ide do vlastného kontextu');
  assert.equal(w.contexts[0].disposeOnDetach, true, 'kontext zaniká s odpojením procesu');
  assert.equal(lease.route, 'direct');
  assert.equal(lease.serverGen, 1, 'lease nesie generáciu grantu');
  assert.equal(lc.episodeGen, 1, 'epizóda je vyznačená pre lifecycle report');
  assert.equal(w.browserSessions.length, 1, 'browser relácia ostáva otvorená počas života karty');
  assert.equal(lc.generation, 1);
  assert.ok(lease.tab, 'lease nesie Tab');
}

// 2. zatvorenie s odvolaním: target aj kontext zmiznú, browser relácia sa zavrie, revoke ide na bránu
{
  const w = world();
  const revokes = [];
  const lc = createStakeLifecycle(deps(w, {revokeEpisode: async gen => { revokes.push(gen); return {revoked: true}; }}));
  await lc.open();
  await lc.close('disabled', {revoke: true});
  assert.equal(w.tabs.length, 0, 'vlastný target zavretý');
  assert.equal(w.contexts.length, 0, 'kontext zahodený');
  assert.ok(w.browserSessions[0].closed, 'browser relácia zavretá');
  assert.equal(lc.revokedAt, 1000, 'čas odvolania');
  assert.deepEqual(revokes, [1], 'odvolanie sa poslalo na bránu podmienené generáciou grantu');
  assert.equal(lc.status, 'closed');
}

// 3. enforce pri vypnutí zavrie kartu; pri povolení neurobí nič
{
  const w = world();
  let off = false;
  const lc = createStakeLifecycle(deps(w, {isOff: () => off}));
  await lc.open();
  await lc.enforce();
  assert.equal(w.tabs.length, 1, 'povolený zber nič nezatvára');
  off = true;
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'vypnutie zavrie kartu');
  assert.equal(lc.revokedAt, 1000);
}

// 4. zlyhanie zatvorenia (target AJ kontext) = nezaručený STOP: stav uncertain, enforce skúša znova, nie je to tichý úspech
{
  const w = world();
  let off = false;
  const d = deps(w, {isOff: () => off});
  const lc = createStakeLifecycle(d);
  const lease = await lc.open();
  lease.browserSession.failClose = 9;             // celá vlna pokusov o closeTarget zlyhá
  w.failClose = 9;                                // aj REST fallback zlyhá
  w.failDispose = 99;                             // a kontext sa tiež nepodarí potvrdene zavrieť
  off = true;
  await lc.enforce();
  assert.equal(lc.status, 'uncertain', 'chyba pri zatváraní nie je úspešný STOP');
  assert.equal(w.tabs.length, 1, 'karta ešte žije');
  assert.ok(lc.revokedAt > 0, 'generácia je odvolaná aj pri nezaručenom zastavení');
  lease.browserSession.failClose = 0; w.failClose = 0; w.failDispose = 0;   // prechodná chyba pominula
  await lc.enforce();                             // druhá vlna: pokusy sa obnovia
  assert.equal(lc.status, 'closed', 'opakovaný pokus zatvorí kartu');
  assert.equal(w.tabs.length, 0);
  assert.equal(w.contexts.length, 0, 'kontext potvrdene zavretý');
  assert.ok(w.log.some(x => /nezaručen|uncertain|nepodarilo zavrieť/i.test(x)), 'hláška o nezaručenom zastavení');
}

// 5. kým je zastavenie nezaručené a starý target žije, open() nesmie otvoriť druhú kartu
{
  const w = world();
  const lc = createStakeLifecycle(deps(w));
  const lease = await lc.open();
  lease.browserSession.failClose = 99;            // zatváranie sa nikdy nepodarí cez session
  w.failClose = 99;                               // ani cez REST
  w.failDispose = 99;                             // ani kontext
  await lc.close('disabled', {revoke: true}).catch(() => {});
  assert.equal(lc.status, 'uncertain');
  await assert.rejects(() => lc.open(), /nezaručen|uncertain|zatvoren/i, 'žiadna druhá karta, kým stará žije');
  assert.equal(w.tabs.length, 1, 'stále len jedna karta');
}

// 6. zmena proxy trasy zavrie kartu BEZ odvolania generácie (dáta ostávajú platné, zber ide na novej trase)
{
  const w = world();
  let route = 'direct';
  const revokes = [];
  const lc = createStakeLifecycle(deps(w, {
    resolveProxy: () => ({enabled: route !== 'direct', error: null, effectiveRoute: route,
      chromeProxyServer: route === 'direct' ? null : route}),
    revokeEpisode: async gen => { revokes.push(gen); return {revoked: true}; }}));
  await lc.open();
  route = 'http://10.0.0.1:8080';
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'karta na starej trase zavretá');
  assert.equal(lc.revokedAt, 0, 'zmena trasy nie je zákaz – generácia sa neodvoláva');
  assert.deepEqual(revokes, [], 'zmena trasy nerevokuje na bráne');
  const lease2 = await lc.open();
  assert.equal(lease2.route, 'http://10.0.0.1:8080');
  assert.equal(w.contexts[0].proxyServer, 'http://10.0.0.1:8080', 'nový kontext ide cez proxy');
}

// 7. proxy fail-closed: chýbajúce tajomstvo = žiadna karta, žiadna priama cesta
{
  const w = world();
  const lc = createStakeLifecycle(deps(w, {resolveProxy: () => ({enabled: true, error: 'missing_proxy_secret:x', effectiveRoute: 'blocked:missing_proxy_secret:x'})}));
  await assert.rejects(() => lc.open(), /missing_proxy_secret/);
  assert.equal(w.tabs.length, 0, 'ani priama karta');
  assert.equal(w.contexts.length, 0, 'žiadny kontext');
}

// 8. startup cleanup: záznamová legacy karta so stake adresou sa zavrie; cudzia karta na stake.com prežije
{
  const w = world();
  w.tabs.push({id: 'LEGACY', url: 'https://stake.com/sports/home', sessions: [], waiters: [], ctx: null});
  w.tabs.push({id: 'USER', url: 'https://stake.com/sports/home', sessions: [], waiters: [], ctx: null});
  const d = deps(w);
  d._state.tabs = {stake: 'LEGACY', nike: 'X1'};
  d._state.routes = {stake: 'direct'};
  const lc = createStakeLifecycle(d);
  await lc.cleanupStartup();
  assert.deepEqual(w.tabs.map(t => t.id), ['USER'], 'legacy vlastná karta zavretá, používateľská prežila');
  assert.ok(!d._state.tabs.stake, 'záznam vymazaný');
  assert.equal(d._state.tabs.nike, 'X1', 'záznamy iných stránok sa nemenia');
}

// 9. startup cleanup: záznamový target s cudzou adresou sa NEZAVRIE (už ho používateľ používa), záznam sa zahodí
{
  const w = world();
  w.tabs.push({id: 'LEGACY', url: 'https://example.com/mail', sessions: [], waiters: [], ctx: null});
  const d = deps(w);
  d._state.tabs = {stake: 'LEGACY'};
  const lc = createStakeLifecycle(d);
  await lc.cleanupStartup();
  assert.deepEqual(w.tabs.map(t => t.id), ['LEGACY'], 'target s cudzou adresou nie je náš – nezatvára sa');
  assert.ok(!d._state.tabs.stake, 'mŕtvy záznam sa zahodí');
}

// 10. startup cleanup bez záznamu: karta na stake.com ostane nedotknutá (nestrieľa sa podľa domény)
{
  const w = world();
  w.tabs.push({id: 'USER', url: 'https://stake.com/sports/home', sessions: [], waiters: [], ctx: null});
  const lc = createStakeLifecycle(deps(w));
  await lc.cleanupStartup();
  assert.deepEqual(w.tabs.map(t => t.id), ['USER'], 'bez záznamu vlastníctva sa nič nezatvára');
}

// 11. čistenie fronty uploadu: isStakeOddsItem rozozná kurzové položky Stake; značky stavu/blokácie nie sú kurzy
{
  assert.ok(isStakeOddsItem({url: 'https://stake.com/_api/v1/graphql', captured_at: 500}));
  assert.ok(!isStakeOddsItem({url: 'https://stake.com/__surebet_state', captured_at: 500}), 'stav nie je kurz');
  assert.ok(!isStakeOddsItem({url: 'https://stake.com/__surebet_blocked', captured_at: 500}), 'hlásenie blokácie nie je kurz');
  assert.ok(!isStakeOddsItem({url: 'https://stake.com/__surebet_traffic', captured_at: 500}), 'telemetria nie je kurz');
  assert.ok(!isStakeOddsItem({url: 'https://nike.sk/_api/v1/graphql', captured_at: 500}), 'iná stránka');
  assert.ok(STAKE_HOST_RE.test('stake.com') && STAKE_HOST_RE.test('www.stake.com') && !STAKE_HOST_RE.test('stake.com.evil.xy'));
}

// 12. graceful shutdown zavrie kartu BEZ odvolania: epizóda žije ďalej, reštart ju pokračuje replayom
{
  const w = world();
  const revokes = [];
  const lc = createStakeLifecycle(deps(w, {revokeEpisode: async gen => { revokes.push(gen); return {revoked: true}; }}));
  await lc.open();
  await lc.shutdown();
  assert.equal(w.tabs.length, 0, 'karta sa pri shutdown zavrie');
  assert.equal(lc.revokedAt, 0, 'graceful shutdown nie je odvolanie');
  assert.deepEqual(revokes, [], 'na bránu nejde žiadny revoke');
  await assert.rejects(() => lc.open(), /shutdown|ukončen/, 'po shutdown sa nič neotvára');
}

// 13. centrálne vypnutie (bookmakers.stake.enabled=false / chyba rozpočtu) blokuje pred vytvorením kontextu –
//     a pred registráciou: zbytočne sa neposúva generácia
{
  const w = world();
  let claimed = 0;
  const lc = createStakeLifecycle(deps(w, {
    access: () => ({blocked: 'central_disabled'}),
    claimEpisode: async () => { claimed++; return {generation: 1, continued: false}; }}));
  await assert.rejects(() => lc.open(), /central_disabled/, 'žiadne otvorenie pri centrálnom zákaze');
  assert.equal(w.contexts.length, 0, 'kontext sa nevytvorí');
  assert.equal(w.tabs.length, 0, 'target sa nevytvorí');
  assert.equal(claimed, 0, 'CAS sa nevolá, kým je zákaz – zbytočne sa neposúva generácia');
}

// 14. centrálny zákaz počas behu: enforce zavrie kartu s odvolaním aj na bráne; po povolení sa otvorí
//     len s novým grantom (odvolaná generácia sa nikdy znovu nepoužije)
{
  const w = world();
  let blocked = null;
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  const lc = createStakeLifecycle(deps(w, {
    access: () => ({blocked}),
    serverGen: () => server.head,
    claimEpisode: eps.claimEpisode,
    revokeEpisode: eps.revokeEpisode,
    forfeitEpisode: eps.forfeitEpisode}));
  const lease = await lc.open();
  assert.equal(lease.serverGen, 1, 'prvý grant je generácia 1');
  blocked = 'budget_failure';
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'budget failure zavrie target');
  assert.ok(lc.revokedAt > 0, 'generácia odvolaná');
  assert.equal(server.head, 2, 'revoke posunul hlavu brány: generácia 1 je trvalo mŕtva');
  assert.equal(store.rec.kind, 'revoked', 'potvrdený revoke zanechá doklad – reštart ho rozpozná ako vlastný');
  blocked = null;
  const lease2 = await lc.open();
  assert.equal(lease2.serverGen, 3, 'znovuotvorenie ide pod NOVÝM grantom – odvolaná sa nikdy znovu nepoužije');
}

// 15. isOff zastaví zber aj keď centrálny prístup nič nehlási; obe cesty končia zavretím
{
  const w = world();
  let off = false;
  const lc = createStakeLifecycle(deps(w, {isOff: () => off, access: () => ({blocked: null})}));
  await lc.open();
  off = true;
  await lc.enforce();
  assert.equal(w.tabs.length, 0);
}

// 16. bez úspešnej CAS registrácie sa NEOTVÁRA (žiadny kontext, žiadny target) – chýbajúci grant nie je oprávnenie
{
  const w = world();
  const lc = createStakeLifecycle(deps(w, {claimEpisode: async () => { throw new Error('conflict'); }}));
  await assert.rejects(() => lc.open(), /conflict/, 'zlyhanie registrácie = žiadna karta');
  assert.equal(w.contexts.length, 0, 'kontext sa nevytvorí');
  assert.equal(w.tabs.length, 0, 'target sa nevytvorí');
}

// 16b. registrátor vracajúci neplatnú generáciu (0/null/false) tiež neotvorí – CAS granty sú vždy >= 1
{
  const w = world();
  for (const bad of [0, null, undefined, false, -1, 1.5]) {
    const lc = createStakeLifecycle(deps(w, {claimEpisode: async () => ({generation: bad, continued: false})}));
    await assert.rejects(() => lc.open(), /neplatn|generáci/i, 'neplatná generácia ' + bad + ' neotvorí');
    assert.equal(w.contexts.length, 0, 'kontext sa nevytvorí pre ' + bad);
  }
  assert.ok(isServerGeneration(1) && isServerGeneration(0), '0 je validný tvar (len nie grant)');
  assert.ok(!isServerGeneration(null) && !isServerGeneration(-1) && !isServerGeneration(1.5));
  assert.ok(!isServerGeneration(false) && !isServerGeneration('0') && !isServerGeneration(''), 'striktne: false/reťazec nie je generácia');
}

// 17. vytlačenie cudzou ŽIVOU epizódou je serverom nemožné: CAS proti udelenej hlave odmietne krádež.
//     Reálne vytlačenie = náš grant zomrie (vlastné odvolanie) a cudzí producent bootstrapne prvý.
{
  const w = world();
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  const revokes = [], forfeits = [];
  const lc = createStakeLifecycle(deps(w, {
    serverGen: () => server.head,
    claimEpisode: eps.claimEpisode,
    revokeEpisode: async gen => { revokes.push(gen); return eps.revokeEpisode(gen); },
    forfeitEpisode: async gen => { forfeits.push(gen); return eps.forfeitEpisode(gen); }}));
  const lease = await lc.open();
  assert.equal(lease.serverGen, 1);
  // pokus cudzieho producenta ukradnúť živú hlavu: server odmietne, naša epizóda je nedotknutá
  const theft = await server.post(1, 'uuid-zlodej-0000-4000-8000-000000000000');
  assert.equal(theft.kind, 'conflict', 'server odmietne krádež udelenej hlavy');
  assert.equal(server.head, 1, 'hlava sa nepohla');
  assert.equal(server.grant.claim, server.calls[0].claim, 'náš grant prežije');
  await lc.enforce();
  assert.equal(w.tabs.length, 1, 'hlava bez vytlačenia kartu nezavrie');
  // reálne vytlačenie: naša epizóda zomrie vlastným odvolaním, cudzí producent vyhrá čerstvú hlavu
  await eps.revokeEpisode(1);                                     // simulované odvolanie (zákaz)
  assert.equal(server.head, 2);
  const foreign = await server.post(2, 'uuid-vitaz2-0000-4000-8000-000000000000');
  assert.equal(foreign.kind, 'ok', 'bootstrap z neudelenej hlavy prejde');
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'vyššia udelená generácia v pláne zavrie kartu');
  assert.equal(revokes.length, 0, 'vytlačenie NEREvokuje – hlava už nie je naša, nie je čo odvolávať');
  assert.deepEqual(forfeits, [3], 'odovzdanie sa zaznamenalo s víťaznou generáciou');
  assert.equal(store.rec && store.rec.kind, 'conflict', 'záznam je trvalý dôkaz konfliktu');
  assert.equal(lc.revokedAt, 0, 'odovzdanie nie je odvolanie (lokálne)');
  // žiadne znovuotvorenie proti živej cudzej epizóde: poison bráni akémukoľvek bootstrapu na jej hlavu
  await assert.rejects(() => lc.open(), /vlastní iný producent|trvalý dôkaz|vytlač/i, 'po vytlačení sa samo neotvorí');
  assert.equal(w.tabs.length, 0);
  assert.equal(server.head, 3, 'hlava víťaza ostala nedotknutá');
}

// 17b. oneskorený plán (nižšia generácia, transportné zlyhanie, null) kartu NEZAVRIE – pauza nie je odvolanie
{
  const w = world();
  let plan = 1;
  const lc = createStakeLifecycle(deps(w, {serverGen: () => plan}));
  const lease = await lc.open();
  assert.equal(lease.serverGen, 1);
  plan = null;                                        // plán sa nedá načítať: pauza, nie revoke
  await lc.enforce();
  assert.equal(w.tabs.length, 1, 'bez čerstvého plánu sa nič nezatvára');
  assert.equal(lc.revokedAt, 0);
  plan = 0;                                           // oneskorený plán (hlava sa ešte nedobehla): tiež len pauza
  await lc.enforce();
  assert.equal(w.tabs.length, 1, 'oneskorený plán kartu nezavrie');
  plan = 1;
  await lc.enforce();
  assert.equal(w.tabs.length, 1, 'návrat plánu na generáciu epizódy je zdravý beh');
}

// 18. neistá odpoveď dispose + potvrdenie zániku na novej relácii = STOP, nie uncertain
{
  const w = world();
  w.disposeSwallow = true;
  const lc = createStakeLifecycle(deps(w));
  const lease = await lc.open();
  w.failDispose = 1;                                  // dispose zhodí kontext, ale odpoveď sa „stratí“
  await lc.close('disabled', {revoke: true});
  assert.equal(lc.status, 'closed', 'potvrdený zánik kontextu na novej relácie je STOP');
  assert.equal(w.contexts.length, 0);
}

// 19. acceptOddsCapture: proveniencia je identita lease objektu, generácia z grantu, fencing vytlačenia
{
  const leaseA = {serverGen: 5}, leaseB = {serverGen: 5};
  const item = {url: 'https://stake.com/_api/v1/graphql', captured_at: 1000};
  // iný lease objekt s ROVNAKOU generáciou sa neprijme
  assert.equal(acceptOddsCapture(item, {capturedLease: leaseA, currentLease: leaseB, phase: 'running', currentGen: 5}).reason, 'lease');
  // mimo behu sa nepublikuje
  assert.equal(acceptOddsCapture(item, {capturedLease: leaseA, currentLease: leaseA, phase: 'stopping', currentGen: 5}).reason, 'lease');
  // bez grantu (stará karta) sa nepublikuje
  const noGrantLease = {};
  assert.equal(acceptOddsCapture({url: 'https://stake.com/_api/v1/graphql', captured_at: 1000},
    {capturedLease: noGrantLease, currentLease: noGrantLease, phase: 'running', currentGen: 5}).reason, 'no_grant');
  // bez čerstvého plánu sa nepublikuje (fail closed)
  assert.equal(acceptOddsCapture({url: 'https://stake.com/_api/v1/graphql', captured_at: 1000},
    {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: null}).reason, 'stale');
  // vytlačenie (plán vyšší ako grant) sa nepublikuje
  assert.equal(acceptOddsCapture({url: 'https://stake.com/_api/v1/graphql', captured_at: 1000},
    {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: 6}).reason, 'stale');
  // oneskorený plán (nižšia generácia) publikáciu nezastaví
  const lag = {url: 'https://stake.com/_api/v1/graphql', captured_at: 1000};
  assert.equal(acceptOddsCapture(lag, {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: 4}).ok, true);
  assert.equal(lag.generation, 5, 'vyznačí sa generáciou grantu, nie plánu');
  // zhoda grantu aj plánu publikuje
  const okItem = {url: 'https://stake.com/_api/v1/graphql', captured_at: 1000};
  const r = acceptOddsCapture(okItem, {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: 5});
  assert.ok(r.ok && r.grant === 5);
  assert.equal(okItem.generation, 5);
  // pred-vyznačené cudzou generáciou sa nikdy nepreznačí
  const pre = {url: 'https://stake.com/_api/v1/graphql', captured_at: 1000, generation: 3};
  assert.equal(acceptOddsCapture(pre, {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: 5}).reason, 'stale');
  // staré zachytenie po vyznačení: bindGeneration staré číslo neprepíše, isStaleGeneration ho odhalí
  assert.ok(isStaleGeneration({url: 'https://stake.com/_api/graphql', captured_at: 5, generation: 1}, 2), 'zastarané pre novú generáciu');
  assert.ok(!isStaleGeneration({url: 'https://stake.com/_api/graphql', captured_at: 5, generation: 2}, 2), 'čerstvé nie je zastarané');
  assert.ok(!isStaleGeneration({url: 'https://stake.com/__surebet_state', captured_at: 5, generation: 1}, 99), 'markery sa nefence-ujú touto cestou');
  const bound = {url: 'https://stake.com/_api/graphql', captured_at: 5};
  bindGeneration(bound, 7);
  bindGeneration(bound, 9);
  assert.equal(bound.generation, 7, 'vyznačenie je jednorázové');
  // ne-kurzové položky sa cez accept neposielajú vôbec
  assert.equal(acceptOddsCapture({url: 'https://stake.com/__surebet_state', captured_at: 5},
    {capturedLease: leaseA, currentLease: leaseA, phase: 'running', currentGen: 5}).reason, 'not_odds');
}

// 20. graceful reštart procesu: uložený grant sa replayne tou istou dvojicou – pokračovanie bez posunu
//     generácie (export žije ďalej); server hlavu neposunie
{
  const server = episodeServer(), store = episodeStore();
  const eps1 = claimerFor(server, store);
  const first = await eps1.claimEpisode();
  assert.equal(first.generation, 1);
  assert.equal(first.continued, false, 'prvá registrácia je nová epizóda');
  assert.equal(store.rec.kind, 'grant', 'grant je trvalo uložený pred použitím');
  // reštart procesu: nový klient nad tým istým záznamom a serverom
  const eps2 = claimerFor(server, store);
  const second = await eps2.claimEpisode();
  assert.equal(second.generation, 1, 'graceful reštart pokračuje v TEJ ISTEJ generácii');
  assert.equal(second.continued, true, 'ide o pokračovanie, nie novú epizódu');
  assert.equal(server.head, 1, 'hlava sa neposunula – export pre-epsizódy žije ďalej');
  assert.equal(server.calls.length, 2, 'replay použil rovnakú dvojicu previous+claim');
  assert.equal(server.calls[0].claim, server.calls[1].claim);
  assert.equal(server.calls[0].previous, server.calls[1].previous);
}

// 21. stratená odpoveď po úspešnom zápise: reštart replayne pending dvojicu – generácia sa udelí len RAZ
{
  const server = episodeServer(), store = episodeStore();
  server.applyThenFail = 1;                           // prvé CAS sa zapíše, ale odpoveď sa stratí
  const eps1 = claimerFor(server, store);
  await assert.rejects(() => eps1.claimEpisode(), /response lost/, 'transportná chyba sa hlási');
  assert.equal(server.head, 1, 'server zápis uplatnil (grant existuje)');
  assert.equal(store.rec.kind, 'pending', 'neuzavretá registrácia je trvalá – reštart ju replayne');
  // reštart: replay tou istou dvojicou potvrdí udelenie bez druhého posunu
  const eps2 = claimerFor(server, store);
  const res = await eps2.claimEpisode();
  assert.equal(res.generation, 1, 'replay potvrdí pôvodne udelenú generáciu');
  assert.equal(server.head, 1, 'žiadny druhý posun – generácia sa udelila len raz');
  assert.equal(store.rec.kind, 'grant');
  assert.equal(server.calls[0].claim, server.calls[1].claim, 'replay nepregeneruje token');
}

// 22. replay konfliktu s UDELENOU hlavou = vytlačenie: hlava víťaza sa NIKDY automaticky neukradne.
// Pokusy sa neblokujú lokálne (operátorov re-enable sa má obnoviť sám), ale každý CAS víťaz odmietne
// a dôkaz konfliktu sa obnoví – jediný trvalý výsledok je fail closed voči skutočnému producentovi.
{
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  await eps.claimEpisode();                           // grant generácie 1
  // pokus cudzieho producenta o krádež živej hlavy: server odmietne – vytlačenie zostáva nemožné
  const theft = await server.post(1, 'uuid-zlodej-0000-4000-8000-000000000000');
  assert.equal(theft.kind, 'conflict');
  assert.equal(server.head, 1, 'krádež sa nepodarí');
  // reálna cesta vytlačenia: náš grant zomrel (odvolanie), víťaz bootstrapol neudelenú hlavu
  await eps.revokeEpisode(1);
  await server.post(2, 'uuid-vitaz-0000-4000-8000-000000000000');
  assert.equal(server.head, 3);
  await assert.rejects(() => eps.claimEpisode(), /vlastní|producent|dôkaz|konflikt/i, 'vytlačenie je odmietnuté');
  assert.equal(store.rec.kind, 'conflict', 'trvalý dôkaz vytlačenia');
  for (let i = 0; i < 3; i++) {
    await assert.rejects(() => eps.claimEpisode(), /vlastní|producent|dôkaz/i, 'ani pri ďalších pokusoch');
  }
  assert.equal(server.head, 3, 'hlava víťaza je nedotknutá');
  assert.equal(server.grant.claim, 'uuid-vitaz-0000-4000-8000-000000000000', 'grant víťaza sa nikdy neprebyl');
  assert.ok(store.rec.kind === 'conflict' || store.rec === null, 'žiaden náš grant sa neurobí');
}

// 23. replay konfliktu s NEUDELENOU hlavou (operátorský bump po disable) = legitímna obnova bootstrapom
{
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  await eps.claimEpisode();                           // grant generácie 1
  // operátor disable+enable: hlava sa posunie bez nového vlastníka
  server.head = 2; server.grant = null;
  await assert.rejects(() => eps.claimEpisode(), /re-enable|novú/i, 'tento pokus zlyhá...');
  assert.equal(store.rec, null, '...ale záznam sa vyčistí – žiadny trvalý konflikt');
  const res = await eps.claimEpisode();               // ďalší pokus bootstrapuje z čerstvého plánu
  assert.equal(res.generation, 3, 'legitímna obnova zaregistruje novú epizódu');
  assert.equal(res.continued, false);
  assert.equal(store.rec.kind, 'grant');
}

// 24. bootstrap prehry súperenia o UDELENÚ hlavu: víťaz sa nikdy neukradne ani náhodným pretekom –
// CAS s previous = jeho hlava by ju posunul, preto poison bráni akémukoľvek bootstrapu proti nej.
// Obnova nastane až posunom hlavy (víťazova epizóda zanikla / operátor re-enable).
{
  const server = episodeServer(), store = episodeStore();
  // iný producent vyhrá hlavu pred naším CASom: planned vráti 0, ale server medzičasom posunul na 1
  server.grant = {generation: 1, claim: 'uuid-iny-0000-4000-8000-000000000000'};
  server.head = 1;
  const eps = claimerFor(server, store, {planned: () => server.head});
  eps.planned = () => 0;                              // prvý pokus má zastaralý plán
  const stalePlanned = eps.planned;
  const epsStale = claimerFor(server, store, {planned: () => 0});
  await assert.rejects(() => epsStale.claimEpisode(), /udelenú hlavu|vlastní iný producent/i, 'prehra súperenia sa hlási');
  assert.equal(store.rec.kind, 'conflict', 'dôkaz: hlava 1 je cudzia – bootstrap proti nej sa zakáže');
  await assert.rejects(() => eps.claimEpisode(), /vlastní iný producent|trvalý dôkaz/i, 'poison bráni krádeži hlavy aj s čerstvým plánom');
  assert.equal(server.head, 1, 'hlava víťaza je nedotknutá');
  assert.equal(server.grant.claim, 'uuid-iny-0000-4000-8000-000000000000');
  // víťazova epizóda zanikne (revoke posunie hlavu bez grantu): hlava sa pohla, reclaim je legitímny
  server.head = 2; server.grant = null;
  const res = await eps.claimEpisode();
  assert.equal(res.generation, 3, 'po zániku víťazovej epizódy sa zaregistruje nová');
}

// 25. revoke epizódy je podmienený CAS posun: potvrdí sa aj replayom; conflict/not_enabled = moot (hlava sa pohla)
{
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  await eps.claimEpisode();                           // grant 1
  server.failNext = 1;                                // prvá revokácia zlyhá transportne
  await assert.rejects(() => eps.revokeEpisode(1), /network down/, 'transportná chyba sa hlási');
  assert.equal(store.rec.kind, 'revoking', 'prebiehajúca revokácia je trvalá pred CAS');
  const res = await eps.revokeEpisode(1);             // retry tou istou dvojicou
  assert.equal(res.revoked, true);
  assert.equal(server.head, 2, 'revoke posunul hlavu – generácia 1 je trvalo mŕtva');
  assert.equal(store.rec.kind, 'revoked', 'potvrdená revokácia zanechá doklad v zázname');
  // hlava sa medzičasom pohla (niekto iný vyhral): revoke je moot, nie je chyba
  const eps2res = await eps.claimEpisode();           // bootstrap na generáciu 3
  assert.equal(eps2res.generation, 3);
  const moot = await eps.revokeEpisode(1);            // revoke starej už-mŕtvej generácie
  assert.equal(moot.revoked, false, 'bez grantu generácie 1 nie je čo revokovať');
}

// 26. neuzavretá revokácia z minulého behu sa dokončí pred registráciou (reštart počas revoke okna)
{
  const server = episodeServer(), store = episodeStore();
  const eps1 = claimerFor(server, store);
  await eps1.claimEpisode();                          // grant 1
  server.failNext = 1;                                // revoke CAS zlyhá transportne: záznam ostane revoking
  await assert.rejects(() => eps1.revokeEpisode(1), /network down/);
  assert.equal(store.rec.kind, 'revoking', 'pád počas revoke okna: stav prebieha v zázname');
  assert.equal(server.head, 1, 'revoke sa ešte neudelil');
  const eps2 = claimerFor(server, store);             // reštart procesu
  const res = await eps2.claimEpisode();              // najprv flush revokácie, potom nová registrácia
  assert.equal(server.head, 3, 'revoke sa dokončil (posun na 2) a nová epizóda zaregistrovala (3)');
  assert.equal(res.generation, 3, 'po dokončenej revokácii sa zaregistruje nová epizóda');
  assert.equal(store.rec.kind, 'grant');
}

// 27. revoke je viazaný na vlastníctvo: cudzí token ani nesprávny previous nikdy nezrevokuje cudziu
// epizódu; vlastnícky revoke (revoke:<grant>) podmieňuje presne odvolávanú generáciu (hlava musí byť ňou)
{
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  await eps.claimEpisode();                           // grant 1, náš token t1
  const ourToken = server.grant.claim;
  // cudzí revoke s iným tokenom: conflict, epizóda žije
  const foreign = await server.post(1, 'revoke:uuid-cudzi-0000-4000-8000-000000000000');
  assert.equal(foreign.kind, 'conflict', 'cudzí revoke token nezabije epizódu');
  assert.equal(server.head, 1);
  assert.equal(server.grant.claim, ourToken, 'náš grant prežije cudzí revoke pokus');
  // vlastnícky revoke so zlým previous (hlava sa posunula medzičasom): conflict, nič sa neposunie
  server.head = 2; server.grant = {generation: 2, claim: 'uuid-iny-0000-4000-8000-000000000000'};
  const wrongPrev = await server.post(1, 'revoke:' + ourToken);
  assert.equal(wrongPrev.kind, 'conflict', 'podmienený CAS nezasiahne pri nesediacom previous');
  assert.equal(server.head, 2, 'hlava víťaza je nedotknutá');
  assert.equal(server.grant.claim, 'uuid-iny-0000-4000-8000-000000000000', 'víťazný grant prežije');
  // ani náš grant token nemôže zrevokovať epizódu, ktorá nie je našou (nesie iný grant v tokene)
  const embedded = await server.post(2, 'revoke:' + ourToken);
  assert.equal(embedded.kind, 'conflict', 'revoke cudzej epizódy naším tokenom je odmietnutý');
}

// 28. epizóda v konflikte: cudzia udelená hlava zostane nedotknutá, ale operátorov re-enable (posun
// hlavy BEZ nového vlastníka) obnoví zber automaticky – bez manuálneho čistenia záznamu
{
  const server = episodeServer(), store = episodeStore();
  server.head = 2; server.grant = {generation: 2, claim: 'uuid-cudzi-0000-4000-8000-000000000000'};
  store.rec = {kind: 'conflict', generation: 2, at: 1000};
  const eps = claimerFor(server, store);
  await assert.rejects(() => eps.claimEpisode(), /vlastní iný producent|udelenú hlavu/i, 'cudzia udelená hlava je fail closed');
  assert.equal(server.head, 2, 'hlava sa neukradne');
  // operátor disable+enable: hlava sa posunie bez grantu – cudzia epizóda je mŕtva, poison už nebráni
  server.head = 3; server.grant = null;
  const res = await eps.claimEpisode();
  assert.equal(res.generation, 4, 'po re-enable sa zaregistruje nová epizóda bez zásahu do záznamu');
}

// 29. integrácia lifecycle + CAS: graceful shutdown a reštart pokračuje v tej istej generácii bez posunu
{
  const server = episodeServer(), store = episodeStore();
  const mk = () => {
    const eps = claimerFor(server, store);
    const w = world();
    return {w, lc: createStakeLifecycle(deps(w, {
      serverGen: () => server.head,
      claimEpisode: eps.claimEpisode,
      revokeEpisode: eps.revokeEpisode,
      forfeitEpisode: eps.forfeitEpisode}))};
  };
  // prvý beh: otvorí a graceful ukončí
  const first = mk();
  const lease = await first.lc.open();
  assert.equal(lease.serverGen, 1);
  await first.lc.shutdown();
  assert.equal(server.head, 1, 'graceful shutdown hlavu neposúva');
  // druhý beh (nový proces): pokračuje replayom v TEJ ISTEJ generácii
  const second = mk();
  const lease2 = await second.lc.open();
  assert.equal(lease2.serverGen, 1, 'reštart pokračuje v tej istej generácii epizódy');
  assert.equal(server.head, 1);
  assert.equal(second.lc.episodeGen, 1);
}

// 30. integrácia: vypnutie počas behu revokuje generáciu na bráne – in-flight zachytenia starej epizódy
//     sa pod novou registráciou nikdy nepublikujú (proveniencia aj generácia)
{
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  let off = false;
  const lc = createStakeLifecycle(deps(world(), {
    isOff: () => off,
    serverGen: () => server.head,
    claimEpisode: eps.claimEpisode,
    revokeEpisode: eps.revokeEpisode,
    forfeitEpisode: eps.forfeitEpisode}));
  const lease = await lc.open();
  const oldCapture = {url: 'https://stake.com/_api/v1/graphql', captured_at: 999};
  off = true;
  await lc.enforce();
  assert.equal(server.head, 2, 'vypnutie revokovalo generáciu 1 na bráne');
  // pre-epizóda zachytenie sa nikdy nepublikuje: lease už nie je aktuálny ani fáza running
  const r = acceptOddsCapture(oldCapture, {capturedLease: lease, currentLease: lc.lease(), phase: lc.phase, currentGen: 2});
  assert.equal(r.ok, false, 'zachytenie zrevokovanej epizódy sa nepublikuje');
  off = false;
  const lease2 = await lc.open();
  assert.equal(lease2.serverGen, 3, 'nová epizóda má novú generáciu');
  // ani po novom otvorení: proveniencia starého lease je mŕtva
  const r2 = acceptOddsCapture(oldCapture, {capturedLease: lease, currentLease: lc.lease(), phase: lc.phase, currentGen: 3});
  assert.equal(r2.ok, false, 'pre-epizóda zachytenie sa nikdy nepublikuje pod novou epizódou');
}

// 31. bootstrap vyžaduje čerstvý plán: bez neho (null) sa neregistruje nič
{
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store, {planned: () => null});
  await assert.rejects(() => eps.claimEpisode(), /plánu/i, 'bez čerstvého plánu sa epizóda neregistruje');
  assert.equal(server.calls.length, 0, 'žiadne CAS volanie bez plánu');
  assert.equal(store.rec, null, 'žiadny zápis');
}

// 32. REGRESIA krádeže cez lokálny stav: poškodený alebo nečitateľný záznam epizódy NIKDY neznamená
// „žiadny záznam“. Tichý bootstrap nad ním by mohol pôsobiť proti živej epizóde (hlava je udelená,
// záznam hovoril pravdu – strata čítania ju nesmie premeniť na oprávnenie).
{
  const server = episodeServer(), store = episodeStore();
  const eps = claimerFor(server, store);
  await eps.claimEpisode();                           // grant 1, živá epizóda na serveri
  // malformed záznam (cudzí tvar / chýbajúce polia): bootstrap je zakázaný
  store.rec = {kind: 'grant'};                        // chýba generation/previous/claim
  await assert.rejects(() => eps.claimEpisode(), /poškodený|cudzieho tvaru/i, 'malformed záznam zastaví bootstrap');
  assert.equal(server.head, 1, 'žiadny posun hlavy');
  store.rec = {kind: 'nepodstatne', generation: 1};   // neznámy tvar
  await assert.rejects(() => eps.claimEpisode(), /poškodený|cudzieho tvaru/i);
  store.rec = 'totally-broken';
  await assert.rejects(() => eps.claimEpisode(), /poškodený|cudzieho tvaru/i);
  assert.equal(server.head, 1, 'cudzia hlava je nedotknutá');
  // nečitateľný záznam (readRecord vyhodí): rovnako fail closed
  const epsBad = createEpisodeClaimer({
    now: () => 1000, casPost: (p, c) => server.post(p, c), randomToken: () => 'uuid-x-0000-4000-8000-000000000000',
    planned: () => server.head,
    readRecord: () => { throw new Error('corrupt json'); },
    writeRecord: async () => {}});
  await assert.rejects(() => epsBad.claimEpisode(), /nedá prečítať|prever state/i, 'nečitateľnosť zastaví bootstrap');
  assert.equal(server.head, 1, 'ani transportne čerstvý plán nepomôže – krádež sa nestane');
}

// 33. virgin server bez inicializácie operátorom (stratený/malformed sites.json stav): bootstrap
// odmietne – zber sa sám neinicializuje, vzkriesenie historickej generácie 1 je vylúčené
{
  const server = episodeServer();
  server.entry = false;                               // simulácia chýbajúcej inicializácie (strata/zmazanie)
  const store = episodeStore();
  const eps = claimerFor(server, store);
  await assert.rejects(() => eps.claimEpisode(), /súperenie|vlastní|producent|inconsistent|neregistruje/i,
    'bez inicializácie operátorom sa epizóda neregistruje');
  assert.equal(server.head, 0, 'hlava sa nikdy neposunie sama');
  assert.ok(!server.grant, 'žiadny grant sa neudelí');
  server.entry = true;                                // operátor inicializoval (sites enable)
  const res = await eps.claimEpisode();
  assert.equal(res.generation, 1, 'po inicializácii prvý bootstrap udelí grant 1');
}

console.log('stake-lifecycle: vsetky testy presli [OK]');
