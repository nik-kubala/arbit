// Životný cyklus vlastnej karty Stake (RESEARCH.md §6.4): vypnutie zdroja zavrie target AJ kontext,
// nielen zastaví plánovač dotazov – stránka, jej WebSockety, workri a podzdroje musia stáť.
// Pravidlá: izolovaný kontext (aj pre direct) vytvorený s disposeOnDetach, takže zanikne aj pri páde
// procesu; vypnutie/zákaz/centrálne disable/zmena serverovej generácie odvolá generáciu (posunie jej
// číslo a revokedAt) a staré položky sa z fronty neodosielajú; STOP je potvrdený LEN keď zmizol target
// AJ kontext (potvrdené cez Target.disposeBrowserContext alebo overením na NOVEJ relácii) – inak je to
// nezaručené zastavenie, identitu si držíme a kým starý kontext žije, nič sa znovu neotvára. Bez
// explicitnej serverovej generácie (celé číslo >= 0; 0 je platná) sa NEOTVÁRA a po odvolaní sa zber
// neobnoví pod tou istou generáciou. Proveniencia kurzu je IDENTITA lease objektu (nie len rovnaké číslo
// generácie) a staré zachytenie sa nikdy nepreznačí na nové. Startup cleanup zatvára iba preukázateľne
// vlastnú legacy kartu (záznam v state.json + PRESNE about:blank alebo stake hostname), nikdy nestrieľa
// podľa domény/slepého hosta do kariet používateľa a nezaručenú úpratu NIKDY nehlási ako „stopped“.
// Centrálne vypnutie (bookmakers.stake.enabled=false) aj zlyhanie rozpočtu sa overujú TU – pred
// vytvorením kontextu/targetu a pri každom enforce, nielen v plánovači dotazov.
export const STAKE_HOST_RE = /(^|\.)stake\.com$/i;
const STAKE_MARKERS = /\/__surebet_(state|blocked|traffic)$/;
const CLOSE_TRIES = 3;

// Kurzová odovzdávka Stake (nie stavová/telemetrická značka) – len tie čistíme z fronty pri odvolaní.
export function isStakeOddsItem(item) {
  const url = String(item && item.url || '');
  if (!/^https?:\/\//i.test(url)) return false;
  let host = '';
  try { host = new URL(url).hostname; } catch (_) { return false; }
  return STAKE_HOST_RE.test(host) && !STAKE_MARKERS.test(url);
}

// Stará generácia nesmie publikovať: kurzová položka zachytená najneskôr v čase odvolania je zastaraná.
// (Položky s generačným číslom rieši main presnejšie – toto je poistka pre neoznačené.)
export function isStaleItem(item, revokedAt) {
  if (!revokedAt || !isStakeOddsItem(item)) return false;
  const at = Number(item.captured_at);
  return !Number.isFinite(at) || at <= revokedAt;
}

// Serverová (brány) generácia zberu: explicitné nezáporné bezpečné celé číslo. 0 je PLATNÁ generácia, nie „žiadna“ –
// preto sa nesmie zamieňať s chýbajúcou hodnotou (null/undefined = generácia neprišla, nezbiera sa).
export function isServerGeneration(v) { return Number.isSafeInteger(v) && v >= 0; }

// Vyznačenie kurzovej položky generáciou GRANTU (generácia v čase otvorenia karty): staré zachytenie sa NIKDY
// nepreznačí na nové (item.generation sa nastaví len raz). Vráti true LEN ak sa generácia teraz vyznačila.
export function bindGeneration(item, grant) {
  if (!isStakeOddsItem(item) || !isServerGeneration(grant)) return false;
  if (item.generation !== undefined) return false;   // už vyznačené – nikdy neprepisujeme
  item.generation = grant;
  return true;
}

// Položka nepatrí AKTUÁLNEJ serverovej generácii (iná alebo žiadna) – nesmie sa publikovať.
export function isStaleGeneration(item, currentGen) {
  if (!isStakeOddsItem(item)) return false;
  return !isServerGeneration(currentGen) || item.generation !== currentGen;
}

// Prijatie kurzového zachytenia na odoslanie. Proveniencia je IDENTITA lease objektu, ktorý kartu otvoril –
// nestačí rovnaké číslo generácie: recyklácia/výmena procesu môže znovu použiť to isté číslo, a vtedy starý
// callback nesmie publikovať. Zber musí bežať a generáciu berieme z GRANTU (capturedLease), nikdy z aktuálneho
// (meniteľného) lease. Vráti {ok:true, grant} a vyznačí položku generáciou grantu, inak {ok:false, reason}.
export function acceptOddsCapture(item, {capturedLease, currentLease, phase, currentGen}) {
  if (!isStakeOddsItem(item)) return {ok: false, reason: 'not_odds'};
  if (!capturedLease || capturedLease !== currentLease || phase !== 'running') return {ok: false, reason: 'lease'};
  const grant = isServerGeneration(capturedLease.serverGen) ? capturedLease.serverGen : null;
  if (!isServerGeneration(grant)) return {ok: false, reason: 'no_grant'};
  bindGeneration(item, grant);
  if (isStaleGeneration(item, currentGen)) return {ok: false, reason: 'stale'};
  return {ok: true, grant};
}

export function createStakeLifecycle(deps) {
  const {
    base, say = () => {}, now = () => Date.now() / 1000,
    listTabs, closeTab, openBrowserSession, openTabSession,
    readState, writeState, resolveProxy, isOff = () => false, access = () => ({blocked: null}),
    serverGen = () => null,                          // generácia brány (grant); bez nej sa karta neotvára a mení sa na odvolanie
    makeTab = s => ({s, closed: s.closed}),          // produkčne `s => new Tab(s)` z cdp.mjs
  } = deps;

  const lc = {
    generation: 0,          // číslo generácie zberu (posúva sa pri otvorení aj odvolaní)
    revokedAt: 0,           // čas posledného odvolania generácie (0 = nikdy)
    revokedServerGen: undefined,  // generácia servera, pod ktorou bolo naposledy odvolané (zber sa neobnoví pod tou istou)
    status: 'idle',         // idle | open | closed | uncertain
    lastError: '',
    stopProof: null,        // explicit proof (nie neaktivita): {at, generation, targetId, route, outcome, error?}
    phase: 'idle',          // idle | running | stopping | stopped | incomplete – pre lifecycle report bráne
    phaseAt: 0,             // čas vstupu do aktuálnej fázy
  };
  let lease = null;         // {targetId, browserContextId, browserSession, session, tab, route, generation}
  let dead = false;         // shutdown: nič sa už neotvára
  let chain = Promise.resolve();
  // Serializácia open/close/enforce: zavretie počas otvárania by inak mohlo prebehnúť pred vytvorením
  // targetu a nechať novootvorenú stránku bežať. Verejné metódy idú cez `run`, vnútorné implementácie
  // sa volajú priamo (inak by enforce čakalo sám na seba).
  const run = fn => { const p = chain.then(fn); chain = p.catch(() => {}); return p; };

  const blockedReason = () => {
    try {
      const a = access();
      if (a && a.blocked) return String(a.blocked);       // centrálne disabled / chyba rozpočtu (fail-closed)
    } catch (_) { return 'budget_failure'; }              // rozpočet sa nedá vyhodnotiť = zákaz, žiadny fallback
    return isOff() ? 'disabled' : '';
  };

  async function closeTarget(l) {
    // Najprv CDP Target.closeTarget (zavrie renderer, workre aj sockety), fallback REST /json/close.
    let closed = false, err = null;
    if (l.browserSession && !l.browserSession.closed) {
      try { await l.browserSession.send('Target.closeTarget', {targetId: l.targetId}); closed = true; }
      catch (e) { err = e; }
    }
    if (!closed) {
      try { await closeTab(base, l.targetId); closed = true; }
      catch (e) { err = err || e; }
    }
    // Overenie cez zoznam kariet: zatvorenie bez potvrdenia je nezaručené zastavenie, nie STOP.
    try {
      const tabs = await listTabs(base);
      if (tabs.some(t => t.id === l.targetId)) { closed = false; err = err || new Error('target_exists'); }
    } catch (e) { err = err || e; closed = false; }       // neviem overiť = nezaručené
    if (!closed) throw err || new Error('close_failed');
  }

  // Potvrdené zavretie izolovaného kontextu: samotné zmiznutie targetu NIE JE dôkaz, že v kontexte nezostal
  // worker/child target/podzdroj. Odpoveď na disposeBrowserContext je neistá → over neprítomnosť kontextu na NOVEJ
  // relácii (Target.getBrowserContexts). Vráti true len pri potvrdenom zániku; nikdy nehádže.
  async function contextGone(browserContextId) {
    let bs = null;
    try {
      bs = await openBrowserSession();
      const res = await bs.send('Target.getBrowserContexts');
      // Chýbajúci/poškodený výsledok NEPOTVRDZUJE zánik – bez poľa je odpoveď neistá (nezaručené zastavenie).
      if (!res || !Array.isArray(res.browserContextIds)) return false;
      return !res.browserContextIds.map(String).includes(String(browserContextId));
    } catch (_) { return false; }                        // nevieme overiť = nezaručené
    finally { try { bs && bs.close(); } catch (_) {} }
  }
  async function disposeContext(l) {
    if (!l.browserContextId) return true;                // nemal by nastať; nič na zatvorenie
    if (l.browserSession && !l.browserSession.closed) {
      try { await l.browserSession.send('Target.disposeBrowserContext', {browserContextId: l.browserContextId}); return true; }
      catch (_) { /* neistá odpoveď → overiť na novej relácii */ }
    }
    return contextGone(l.browserContextId);
  }
  function closeLeaseSessions(l) {
    try { l.session && l.session.close(); } catch (_) {}
    try { l.browserSession && l.browserSession.close(); } catch (_) {}
  }

  async function dropStateRecord(st, id) {
    const tabs = {...st.tabs}, routes = {...st.routes};
    delete tabs.stake;
    delete routes.stake;
    await writeState({...st, tabs, routes}, id);
  }

  // Zatvorenie karty. revoke=true (zákaz/vypnutie/ukončenie/zmena generácie): odvolá generáciu – dáta zachytené
  // doteraz sa už nesmú publikovať. revoke=false (zmena trasy, výmena karty): dáta ostávajú platné.
  // STOP je potvrdený len vtedy, keď zmizol TARGET AJ KONTEXT; chyba/neistota = status 'uncertain', identitu
  // (lease) si DRŽÍME a enforce() skúša znova – bez nového povolenia sa nič neotvára, kým starý kontext žije.
  async function closeImpl(reason, {revoke = false} = {}) {
    const l = lease;
    if (revoke) { lc.revokedAt = Math.max(lc.revokedAt, now()); lc.generation++; if (l) lc.revokedServerGen = l.serverGen; }
    lc.phase = 'stopping'; lc.phaseAt = now();
    if (!l) { lc.status = 'closed'; lc.phase = 'stopped'; lc.phaseAt = now(); return; }
    let err = null;
    for (let i = 0; i < CLOSE_TRIES; i++) {
      try { await closeTarget(l); err = null; break; }
      catch (e) { err = e; }
    }
    // Nezávisle od targetu požadujeme POTVRDENÉ zavretie kontextu (target preč ≠ kontext preč).
    let ctxGone = false;
    try { ctxGone = await disposeContext(l); } catch (e) { if (!err) err = e; }
    if (ctxGone) err = null;                 // kontext je preč ⇒ target aj jeho workre/podzdroje sú preč
    if (!ctxGone || err) {
      lc.status = 'uncertain';
      lc.phase = 'incomplete'; lc.phaseAt = now();
      lc.lastError = String((err && err.message) || 'kontext sa nepodarilo potvrdene zavrieť');
      lc.stopProof = {at: now(), generation: l.generation, targetId: l.targetId, route: l.route,
        outcome: 'uncertain', error: lc.lastError.slice(0, 120)};
      say('Stake: zastavenie karty sa nepodarilo potvrdiť (' + lc.lastError + ') – zastavenie je NEZARUČENÉ, skúšam znova.');
      throw err || new Error('kontext sa nepodarilo potvrdene zavrieť');
    }
    closeLeaseSessions(l);
    lc.stopProof = {at: now(), generation: l.generation, targetId: l.targetId, route: l.route, outcome: 'closed'};
    lease = null;
    lc.status = 'closed';
    lc.phase = 'stopped'; lc.phaseAt = now();
    lc.lastError = '';
    if (reason) say('Stake: karta zavretá (' + reason + ')' + (revoke ? ' – generácia odvolaná, zastarané položky sa neodosielajú.' : '.'));
  }

  async function openImpl() {
    if (dead) throw new Error('ukončený program (shutdown)');
    if (lc.status === 'uncertain' || lease)
      throw new Error('zatvorenie predošlej karty je nezaručené – nová sa neotvorí, kým stará žije');
    const why = blockedReason();
    if (why) throw new Error('zber zakázaný (' + why + ')');
    // Generácia brány (grant) musí byť explicitná: bez nej nevieme, ktorej epizóde dáta patria, preto sa neotvára.
    const grant = serverGen();
    if (!isServerGeneration(grant)) throw new Error('chýba generácia servera (brány) – karta sa neotvára');
    // Po odvolaní sa zber neobnoví pod TOU ISTOU generáciou: chýbajúca/nezmenená generácia nie je oprávnenie.
    if (lc.revokedServerGen !== undefined && grant === lc.revokedServerGen)
      throw new Error('generácia servera sa neposunula po odvolaní (' + grant + ') – zber sa neobnoví pod tou istou generáciou');
    const proxy = resolveProxy();
    // Proxy fail-closed: chýbajúce tajomstvo alebo chyba konfigurácie = žiadna karta, nikdy nie priama cesta.
    if (proxy.enabled && (proxy.error || !proxy.chromeProxyServer))
      throw new Error('Proxy fail-closed (stake): ' + (proxy.error || 'missing_proxy_server'));
    const bs = await openBrowserSession();
    let targetId = null, browserContextId = null;
    try {
      const {browserContextId: ctx} = await bs.send('Target.createBrowserContext', {
        disposeOnDetach: true,
        ...(proxy.enabled && proxy.chromeProxyServer
          ? {proxyServer: proxy.chromeProxyServer, proxyBypassList: '<-loopback>'} : {}),
      });
      browserContextId = ctx;
      try {
        ({targetId} = await bs.send('Target.createTarget', {url: 'about:blank', browserContextId, newWindow: true, background: false}));
      } catch (e) {
        throw e;   // kontext upratuje spoločný catch nižšie (s potvrdením)
      }
      try {
        const {windowId} = await bs.send('Browser.getWindowForTarget', {targetId});
        await bs.send('Browser.setWindowBounds', {windowId, bounds: {width: 1000, height: 850}});
      } catch (_) {}
      // Zákaz/centrálne vypnutie/zmena generácie mohli prísť počas otvárania: overiť tesne predtým, než sa karta odovzdá.
      const late = blockedReason();
      if (late) throw new Error('zber zakázaný (' + late + ')');
      if (serverGen() !== grant) throw new Error('generácia servera sa zmenila počas otvárania karty');
      let info = null;
      for (let i = 0; i < 20 && !info; i++) {
        info = (await listTabs(base)).find(t => t.id === targetId) || null;
        if (!info) await new Promise(r => setTimeout(r, 200));
      }
      if (!info) throw new Error('karta sa nenašla v zozname kariet');
      const session = await openTabSession(info);
      const generation = lc.generation + 1;
      lease = {targetId, browserContextId, browserSession: bs, session, tab: await makeTab(session, proxy),
        route: proxy.effectiveRoute || 'direct', info, generation, proxy, serverGen: grant};
      lc.generation = generation;
      lc.status = 'open';
      lc.phase = 'running'; lc.phaseAt = now();
      return lease;
    } catch (e) {
      // Otvorenie zlyhalo (vrátane neskorého zákazu): vlastný target aj kontext musíme POTVRDENE upratať,
      // inak by v prehliadači zostal skrytý kontext. Neisté zavretie = nezaručené: identitu si DRŽÍME
      // (neúplný lease) a enforce() to skúsi znova – nová karta sa neotvorí, kým starý kontext žije.
      if (targetId) { try { await closeTab(base, targetId); } catch (_) {} }
      if (browserContextId) {
        let gone = false;
        try { gone = await disposeContext({browserSession: bs, browserContextId}); } catch (_) {}
        if (!gone) {
          lease = {targetId, browserContextId, browserSession: bs, session: null, tab: null,
            route: null, info: null, generation: lc.generation, proxy: null, serverGen: grant, partial: true};
          lc.status = 'uncertain';
          lc.phase = 'incomplete'; lc.phaseAt = now();
          lc.lastError = 'čiastočné otvorenie: kontext sa nepodarilo potvrdene zavrieť';
          lc.stopProof = {at: now(), generation: lc.generation, targetId, route: null,
            outcome: 'uncertain', error: lc.lastError};
          say('Stake: čiastočné otvorenie – kontext sa nepodarilo potvrdene zavrieť, skúšam znova (nová karta sa neotvára).');
          throw e;
        }
      }
      try { bs.close(); } catch (_) {}
      throw e;
    }
  }

  // Vynútenie pravidiel bez čakania na slučku zberača: vypnutie/zákaz/zmena generácie/zmena trasy/nezaručené zastavenie.
  async function enforceImpl() {
    const why = blockedReason();
    if (why && (lease || lc.status === 'uncertain')) {
      await closeImpl(why, {revoke: true}).catch(() => {});
      return;
    }
    if (lc.status === 'uncertain') {
      await closeImpl('retry', {revoke: !!lc.revokedAt}).catch(() => {});
      return;
    }
    if (!lease) return;
    // Zmena serverovej (brány) generácie: staré zachytenia patria inému grantu – kartu odvoláme aj bez zákazu plánu.
    let gen = null;
    try { gen = serverGen(); } catch (_) { gen = null; }
    if (gen !== lease.serverGen) { await closeImpl('zmena generácie servera', {revoke: true}).catch(() => {}); return; }
    // Zmena proxy trasy: karta na starej trase sa zavrie (bez odvolania – trasa nie je zákaz),
    // slučka ju otvorí znova na novej trase. Neznáma trasa (chyba) je fail-closed = zavrieť s odvolaním.
    let route = null;
    try { route = (resolveProxy() || {}).effectiveRoute || 'direct'; }
    catch (_) { await closeImpl('chyba proxy trasy', {revoke: true}).catch(() => {}); return; }
    if (route !== lease.route) await closeImpl('zmena trasy na ' + route, {revoke: false}).catch(() => {});
  }

  // Startup cleanup: iba preukázateľne vlastná legacy karta (záznam v state.json zo staršej verzie,
  // ktorá kontext nezahadzovala). Vlastná adresa = presne about:blank alebo hostname stake.com; nič iné
  // (ani neznámy/prázdny host) sa nezatvára – cudziu kartu používateľa nechávame na pokoji.
  // Vráti true = úprata hotová (alebo nebolo čo upratovať); false = nepodarilo sa/nevydokázalo (Chrome nedostupný),
  // volajúci má skúsiť znova – vtedy sa NIKDY nehlási fáza „stopped“.
  async function cleanupImpl() {
    const failCleanup = () => { if (lc.phase !== 'running') { lc.phase = 'incomplete'; lc.phaseAt = now(); } return false; };
    // Chyba čítania stavu = neviem, čo je vlastné: NEZNÁME, nič sa nezatvára ani nezahadzuje, skúsiť znova.
    let st = null;
    try { st = readState(); } catch (_) { return failCleanup(); }
    const id = st && st.tabs && st.tabs.stake;
    if (!id) return true;
    let tabs = [];
    try { tabs = await listTabs(base); } catch (_) { return failCleanup(); }   // Chrome nebeží: nič sa nezatvára, skúsiť znova
    const t = tabs.find(x => x.id === id);
    if (!t) { await dropStateRecord(st, id); return true; }
    let host = '';
    try { host = new URL(t.url).hostname; } catch (_) {}
    const ownish = STAKE_HOST_RE.test(host) || String(t.url) === 'about:blank';
    if (!ownish) {
      await dropStateRecord(st, id);
      say('Stake: záznamový target má cudziu adresu – nechávam ho používateľovi.');
      return true;
    }
    try { await closeTab(base, id); } catch (_) { return failCleanup(); }     // zatvorenie sa nepodarilo: vlastníctvo ostáva, skúsiť znova
    try {
      const rest = await listTabs(base);
      if (rest.some(x => x.id === id)) {
        say('Stake: legacy kartu sa nepodarilo zavrieť – zastavenie nezaručené, vlastníctvo si držím a skúsim znova.');
        return failCleanup();                                             // záznam sa NIKDY nezahodí pri nezatvorenom targete
      }
      say('Stake: zavretá vlastná karta z predošlého behu (legacy záznam).');
    } catch (_) { return failCleanup(); }                                 // overenie zlyhalo = nezaručené, skúsiť znova
    await dropStateRecord(st, id);
    return true;
  }
  lc.close = (reason, opts) => run(() => closeImpl(reason, opts));
  lc.open = () => run(openImpl);
  lc.enforce = () => run(enforceImpl);
  lc.cleanupStartup = () => run(cleanupImpl);
  lc.shutdown = () => run(async () => {
    dead = true;
    if (!lease && !await cleanupImpl()) return;
    await closeImpl('shutdown', {revoke: true}).catch(() => {});
  });
  lc.lease = () => lease;
  return lc;
}
