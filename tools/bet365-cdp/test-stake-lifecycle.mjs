// Testy životného cyklu Stake karty bez Chrome a bez siete: atrapa CDP simuluje ciele, kontexty a zlyhania.
// Pokrýva vypnutie (zavretie vlastného targetu aj kontextu), zlyhanie zatvorenia (nezaručený STOP),
// startup cleanup len preukázateľne vlastnej legacy karty, zmenu proxy trasy a čistenie fronty uploadu.
import assert from 'node:assert/strict';
import {createStakeLifecycle, isStakeOddsItem, STAKE_HOST_RE, isServerGeneration, bindGeneration, isStaleGeneration, acceptOddsCapture} from './stake-lifecycle.mjs';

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
    serverGen: () => 0,          // explicitná generácia brány; 0 je platná generácia
    _state: state,
    ...over,
  };
}

// 1. otvorenie vždy vytvorí izolovaný kontext s disposeOnDetach aj bez proxy (direct trasa)
{
  const w = world();
  const lc = createStakeLifecycle(deps(w));
  const lease = await lc.open();
  assert.equal(w.contexts.length, 1, 'aj direct ide do vlastného kontextu');
  assert.equal(w.contexts[0].disposeOnDetach, true, 'kontext zaniká s odpojením procesu');
  assert.equal(lease.route, 'direct');
  assert.equal(w.browserSessions.length, 1, 'browser relácia ostáva otvorená počas života karty');
  assert.ok(!w.browserSessions[0].closed);
  assert.equal(lc.generation, 1);
  assert.ok(lease.tab, 'lease nesie Tab');
}

// 2. zatvorenie s odvolaním: target aj kontext zmiznú, browser relácia sa zavrie, revokedAt je nastavený
{
  const w = world();
  const lc = createStakeLifecycle(deps(w));
  await lc.open();
  await lc.close('disabled', {revoke: true});
  assert.equal(w.tabs.length, 0, 'vlastný target zavretý');
  assert.equal(w.contexts.length, 0, 'kontext zahodený');
  assert.ok(w.browserSessions[0].closed, 'browser relácia zavretá');
  assert.equal(lc.revokedAt, 1000, 'čas odvolania');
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
  assert.ok(d._stakeLog || w.log.some(x => /nezaručen|uncertain|nepodarilo zavrieť/i.test(x)), 'hláška o nezaručenom zastavení');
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
  const lc = createStakeLifecycle(deps(w, {resolveProxy: () => ({enabled: route !== 'direct', error: null, effectiveRoute: route,
    chromeProxyServer: route === 'direct' ? null : route})}));
  await lc.open();
  route = 'http://10.0.0.1:8080';
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'karta na starej trase zavretá');
  assert.equal(lc.revokedAt, 0, 'zmena trasy nie je zákaz – generácia sa neodvoláva');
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

// 12. shutdown zavrie kartu a odvolá generáciu (zákaz znovuotvorenia bez nového povolenia rieši slučka)
{
  const w = world();
  const lc = createStakeLifecycle(deps(w));
  await lc.open();
  await lc.shutdown();
  assert.equal(w.tabs.length, 0);
  assert.ok(lc.revokedAt > 0);
  await assert.rejects(() => lc.open(), /shutdown|ukončen/, 'po shutdown sa nič neotvára');
}
// 13. centrálne vypnutie (bookmakers.stake.enabled=false / chyba rozpočtu) blokuje pred vytvorením kontextu
{
  const w = world();
  const lc = createStakeLifecycle(deps(w, {access: () => ({blocked: 'central_disabled'})}));
  await assert.rejects(() => lc.open(), /central_disabled/, 'žiadne otvorenie pri centrálnom zákaze');
  assert.equal(w.contexts.length, 0, 'kontext sa nevytvorí');
  assert.equal(w.tabs.length, 0, 'target sa nevytvorí');
}

// 14. centrálny zákaz počas behu: enforce zavrie kartu s odvolaním; po povolení sa otvorí znova (nová generácia)
{
  const w = world();
  let blocked = null, gen = 0;
  const lc = createStakeLifecycle(deps(w, {access: () => ({blocked}), serverGen: () => gen}));
  await lc.open();
  assert.equal(lc.generation, 1);
  blocked = 'budget_failure';
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'budget failure zavrie target');
  assert.ok(lc.revokedAt > 0, 'generácia odvolaná');
  blocked = null;
  // Po odvolaní sa zber NEobnoví pod tou istou generáciou: chýbajúca/nezmenená generácia nie je oprávnenie.
  await assert.rejects(() => lc.open(), /neposunul|generáci/i, 'tá istá generácia (0) po odvolaní neotvára');
  gen = 1;                                        // server posunul generáciu (0 → 1) = nové oprávnenie
  const lease = await lc.open();
  assert.equal(lc.generation, 3, 'odvolanie aj otvorenie posúvajú lokálnu generáciu – žiadne oživenie cache');
  assert.equal(lease.serverGen, 1);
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

// 16. bez explicitnej generácie brány sa NEOTVÁRA (žiadny kontext, žiadny target) – chýbajúca generácia nie je oprávnenie
{
  const w = world();
  const lc = createStakeLifecycle(deps(w, {serverGen: () => null}));
  await assert.rejects(() => lc.open(), /generáci/i, 'bez generácie sa karta neotvára');
  assert.equal(w.contexts.length, 0, 'kontext sa nevytvorí');
  assert.equal(w.tabs.length, 0, 'target sa nevytvorí');
  assert.ok(!isServerGeneration(null) && !isServerGeneration(undefined) && !isServerGeneration(-1) && !isServerGeneration(1.5));
  assert.ok(!isServerGeneration(false) && !isServerGeneration('0') && !isServerGeneration(''), 'striktne: false/reťazec nie je generácia');
  assert.ok(isServerGeneration(0) && isServerGeneration(1), '0 je platná generácia');
}

// 17. po odvolaní sa zber NEobnoví pod TOU ISTOU generáciou (0); posun 0 → 1 je nové oprávnenie – a staré
//     zachytenie sa NIKDY nepreznačí na nové (publikácia so zastaranou generáciou sa zamietne)
{
  const w = world();
  let gen = 0, blocked = null;
  const lc = createStakeLifecycle(deps(w, {serverGen: () => gen, access: () => ({blocked})}));
  const lease = await lc.open();
  assert.equal(lease.serverGen, 0);
  const before = {url: 'https://stake.com/_api/graphql', captured_at: 1};
  assert.ok(bindGeneration(before, lease.serverGen), 'zachytenie sa vyznačí generáciou grantu');
  assert.equal(before.generation, 0);
  blocked = 'central_disabled';
  await lc.enforce();                                       // zákaz v generácii 0 → odvolanie
  assert.equal(lc.revokedServerGen, 0, 'zapamätá si odvolanú generáciu servera');
  blocked = null;
  await assert.rejects(() => lc.open(), /neposunul|generáci/i, 'tá istá generácia (0) po odvolaní neotvára');
  gen = 1;                                                  // server posunul generáciu (0 → 1) = nové oprávnenie
  const lease2 = await lc.open();
  assert.equal(lease2.serverGen, 1);
  // Staré zachytenie sa NESMIE preznačiť na novú generáciu a je zastarané (nesmie sa publikovať).
  assert.ok(!bindGeneration(before, 1), 'už vyznačené sa nepreznačí');
  assert.equal(before.generation, 0, 'staré zachytenie si drží pôvodnú generáciu');
  assert.ok(isStaleGeneration(before, 1), 'publikácia starého zachytenia pod novou generáciou sa zamietne');
  const after = {url: 'https://stake.com/_api/graphql', captured_at: 2};
  assert.ok(bindGeneration(after, lease2.serverGen));
  assert.ok(!isStaleGeneration(after, 1), 'nové zachytenie patrí novej generácii');
  assert.ok(isStaleGeneration({url: 'https://stake.com/_api/graphql', captured_at: 2}, 1), 'bez vyznačenia = zastarané');
  assert.ok(!isStaleGeneration({url: 'nike.sk/x', captured_at: 2}, 1), 'iná stránka sa nehodnotí');
}

// 17b. zmena generácie počas behu (bez zákazu plánu) kartu odvolá; staré zachytenie ostáva staré
{
  const w = world();
  let gen = 0;
  const lc = createStakeLifecycle(deps(w, {serverGen: () => gen}));
  await lc.open();
  const before = {url: 'https://stake.com/_api/graphql', captured_at: 1};
  bindGeneration(before, 0);
  gen = 1;                                                  // brána posunula generáciu (bez „disabled“ v pláne)
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'zmena generácie zavrie kartu');
  assert.equal(lc.revokedServerGen, 0);
  assert.ok(isStaleGeneration(before, 1), 'staré zachytenie je zastarané pre novú generáciu');
  const lease2 = await lc.open();                           // pod novou generáciou sa otvorí
  assert.equal(lease2.serverGen, 1);
}

// 18. potvrdené zavretie kontextu: keď dispose zlyhá a KONTEXT zostane, STOP je nezaručený (nie úspech)
{
  const w = world();
  const lc = createStakeLifecycle(deps(w));
  await lc.open();
  assert.equal(w.contexts.length, 1);
  w.failDispose = 99;                                       // kontext zostane živý
  await lc.close('stop', {revoke: true}).catch(() => {});
  assert.equal(lc.status, 'uncertain', 'nezaručené zavretie kontextu = uncertain');
  assert.equal(lc.phase, 'incomplete', 'nezaručené = incomplete, nikdy stopped');
  assert.ok(lc.lease(), 'identitu (lease) si držíme');
  assert.equal(lc.stopProof.outcome, 'uncertain');
  await assert.rejects(() => lc.open(), /nezaručen|zatvoren/i, 'kým starý kontext žije, nová karta nie');
  w.failDispose = 0;
  await lc.enforce();                                       // druhá vlna: kontext sa potvrdene zavrie
  assert.equal(lc.status, 'closed');
  assert.equal(lc.phase, 'stopped');
  assert.equal(w.contexts.length, 0, 'kontext potvrdene zavretý');
}

// 19. neistá odpoveď dispose, ale kontext naozaj zmizol: overenie na NOVEJ relácii (getBrowserContexts) to potvrdí
{
  const w = world();
  const lc = createStakeLifecycle(deps(w));
  await lc.open();
  w.failDispose = 99; w.disposeSwallow = true;              // odpoveď zlyhala, kontext však zmizol
  await lc.close('stop', {revoke: true});
  assert.equal(lc.status, 'closed', 'overenie na novej relácii potvrdí neprítomnosť kontextu');
  assert.equal(lc.phase, 'stopped');
  assert.equal(w.contexts.length, 0);
  assert.equal(lc.stopProof.outcome, 'closed');
}

// 20. chyba resolveProxy pri enforce: zavrie kartu s odvolaním (FAIL-CLOSED), nie ponechanie starej trasy
{
  const w = world();
  let boom = false;
  const lc = createStakeLifecycle(deps(w, {resolveProxy: () => {
    if (boom) throw new Error('proxy config broken');
    return {enabled: false, error: null, effectiveRoute: 'direct'};
  }}));
  await lc.open();
  boom = true;
  await lc.enforce();
  assert.equal(w.tabs.length, 0, 'neznáma trasa zavrie kartu');
  assert.ok(lc.revokedAt > 0, 'neznáma trasa je fail-closed – odvoláva generáciu');
}

// 21. vlastná legacy karta = PRESNE about:blank alebo stake hostname; nič iné (dátová/neznáma adresa) sa nezatvára
{
  const ab = world();
  ab.tabs.push({id: 'AB', url: 'about:blank', sessions: [], waiters: [], ctx: null});
  const d = deps(ab); d._state.tabs = {stake: 'AB'};
  await createStakeLifecycle(d).cleanupStartup();
  assert.deepEqual(ab.tabs.map(t => t.id), [], 'presne about:blank je vlastná a zavrie sa');

  const data = world();
  data.tabs.push({id: 'D', url: 'data:text/html,ahoj', sessions: [], waiters: [], ctx: null});
  const dd = deps(data); dd._state.tabs = {stake: 'D'};
  await createStakeLifecycle(dd).cleanupStartup();
  assert.deepEqual(data.tabs.map(t => t.id), ['D'], 'dátová adresa (prázdny host) sa NEZATVÁRA');
  assert.ok(!dd._state.tabs.stake, 'mŕtvy záznam sa zahodí');
}

// 22. nezaručená úprata legacy karty NIKDY nehlási „stopped“, len „incomplete“ a drží vlastníctvo
{
  const w = world();
  w.tabs.push({id: 'LEGACY', url: 'https://stake.com/x', sessions: [], waiters: [], ctx: null});
  const d = deps(w); d._state.tabs = {stake: 'LEGACY'};
  w.failClose = 99;                                         // zatvorenie legacy karty zlyhá
  const lc = createStakeLifecycle(d);
  const ok = await lc.cleanupStartup();
  assert.equal(ok, false, 'nepodarilo sa = false');
  assert.equal(lc.phase, 'incomplete', 'nezaručená úprata NIKDY nehlási stopped');
  assert.notEqual(lc.phase, 'stopped');
  assert.equal(d._state.tabs.stake, 'LEGACY', 'vlastníctvo si držíme (skúsime znova)');
  await lc.shutdown();
  assert.equal(lc.phase, 'incomplete', 'ukončenie procesu bez otvoreného lease nezmaže neúspešný legacy STOP');
}

// 23. proveniencia kurzového zachytenia: musí ísť o PRESNE ten istý lease objekt, nie len rovnaké číslo generácie
{
  const A = {serverGen: 0}, B = {serverGen: 0};       // dva RÔZNE lease s ROVNAKOU generáciou (recyklácia/výmena procesu)
  const m = {url: 'https://stake.com/_api/graphql', captured_at: 1};
  const r1 = acceptOddsCapture(m, {capturedLease: A, currentLease: B, phase: 'running', currentGen: 0});
  assert.equal(r1.ok, false, 'iný lease objekt s rovnakou generáciou sa NEPRIJME');
  assert.equal(r1.reason, 'lease');
  assert.equal(m.generation, undefined, 'odmietnuté zachytenie sa nevyznačí');
  const r2 = acceptOddsCapture(m, {capturedLease: A, currentLease: A, phase: 'running', currentGen: 0});
  assert.ok(r2.ok && r2.grant === 0);
  assert.equal(m.generation, 0);
  const mk = at => ({url: 'https://stake.com/_api/graphql', captured_at: at});
  assert.equal(acceptOddsCapture(mk(2), {capturedLease: A, currentLease: A, phase: 'stopped', currentGen: 0}).reason, 'lease', 'nebežiaci zber neprijme');
  assert.equal(acceptOddsCapture(mk(3), {capturedLease: A, currentLease: A, phase: 'running', currentGen: 1}).reason, 'stale', 'zmenená generácia = zastarané');
  const C = {serverGen: null};
  assert.equal(acceptOddsCapture(mk(4), {capturedLease: C, currentLease: C, phase: 'running', currentGen: 0}).reason, 'no_grant', 'lease bez grantu neprijme');
  const m2 = {url: 'https://stake.com/_api/graphql', captured_at: 5, generation: 0};
  acceptOddsCapture(m2, {capturedLease: A, currentLease: A, phase: 'running', currentGen: 0});
  assert.equal(m2.generation, 0, 'staré vyznačenie sa neprepíše');
  assert.equal(acceptOddsCapture({url: 'https://stake.com/__surebet_state', captured_at: 6}, {capturedLease: A, currentLease: A, phase: 'running', currentGen: 0}).reason, 'not_odds');
}

// 24. poškodená odpoveď Target.getBrowserContexts (chýbajúce pole) NEPOTVRDZUJE zánik kontextu → nezaručené
{
  const w = world();
  const lc = createStakeLifecycle(deps(w));
  await lc.open();
  w.failDispose = 99; w.badContexts = true;                  // dispose zlyhá a overenie vráti chýbajúce pole
  await lc.close('stop', {revoke: true}).catch(() => {});
  assert.equal(lc.status, 'uncertain', 'chýbajúce pole nepotvrdzuje zánik kontextu');
  assert.equal(lc.phase, 'incomplete');
  assert.ok(lc.lease(), 'identitu si držíme');
  w.failDispose = 0; w.badContexts = false;
  await lc.enforce();
  assert.equal(lc.status, 'closed', 'po oprave sa kontext potvrdene zavrie');
  assert.equal(w.contexts.length, 0);
}

console.log('stake-lifecycle: všetky testy prešli ✅');
