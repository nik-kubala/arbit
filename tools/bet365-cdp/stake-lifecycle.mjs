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
// (meniteľného) lease. Vytlačenie = čerstvý plán hlási VYŠŠIU generáciu, než je grant – zastarané.
// Oneskorený plán (nižšia: CAS už posunul server dopredu, plán ho dobehne) zachytenie nezahodí.
// Vráti {ok:true, grant} a vyznačí položku generáciou grantu, inak {ok:false, reason}.
export function acceptOddsCapture(item, {capturedLease, currentLease, phase, currentGen}) {
  if (!isStakeOddsItem(item)) return {ok: false, reason: 'not_odds'};
  if (!capturedLease || capturedLease !== currentLease || phase !== 'running') return {ok: false, reason: 'lease'};
  const grant = isServerGeneration(capturedLease.serverGen) ? capturedLease.serverGen : null;
  if (!isServerGeneration(grant)) return {ok: false, reason: 'no_grant'};
  bindGeneration(item, grant);
  if (item.generation !== grant) return {ok: false, reason: 'stale'};      // pred-vyznačené cudzou generáciou
  // fail closed: bez čerstvého plánu (null) nevieme, či sme vytlačení; vytlačenie = plán pozná vyššiu generáciu.
  if (!isServerGeneration(currentGen) || currentGen > grant) return {ok: false, reason: 'stale'};
  return {ok: true, grant};
}

// Epizodický klient CAS registrácie (POST /api/ingest-stake-generation; zdieľané rozhranie brány):
// stav epizódy žije v JEDNOM zázname (state.json), ktorý prechádza stavmi:
//   {generation, previous, claim}        – potvrdený grant epizódy (alebo nepotvrdený zápis, čaká na replay)
//   + pending:true                       – CAS ešte nepotvrdené: reštart replayne TÚ ISTÚ dvojicu, nikdy novú
//   {revoking, previous, claim}          – prebieha odvolanie: CAS posun čerstvým tokenom, podmienený generáciou
//   {conflict, generation}               – vytlačenie dokázané serverom: TRVALO fail closed, žiadna krádež
//                                          hlavy víťaza; obnova len explicitná oprava záznamu operátorom
// Transportná chyba = retry s nezmeneným záznamom. Konflikt pri replay vlastného grantu je jediný možný
// dôkaz vytlačenia – iný stav nikdy nie je dôvod začať znova od hlavy (nesmie sa automaticky ukradnúť).
export function createEpisodeClaimer({casPost, randomToken, planned, readRecord, writeRecord,
                                      now = () => Date.now() / 1000}) {
  const valid = (r, kind) => r && typeof r === 'object' && r.kind === kind
    && isServerGeneration(r.generation) && isServerGeneration(r.previous)
    && typeof r.claim === 'string' && r.claim.length >= 8 ? r : null;
  async function cas(previous, claim) {
    const out = await casPost(previous, claim);
    if (!out || typeof out !== 'object') throw new Error('CAS: žiadna odpoveď brány');
    if (out.kind === 'conflict') return {conflict: true, generation: out.generation, claimed: out.claimed !== false};
    if (!isServerGeneration(out.generation) || out.generation !== previous + 1)
      throw new Error('CAS: brána vrátila poškodenú generáciu epizódy');
    return {conflict: false, generation: out.generation, advanced: out.advanced === true};
  }
  async function replayRevoke(r) {
    // CAS posun = grant generácie r.generation zhasne okamžite a trvalo. Conflict/not_enabled = hlava
    // sa už pohla inak alebo stránka nepovoľuje zber: generácia je mŕtva tak či tak – záznam zhasne.
    const res = await cas(r.previous, r.claim);
    if (!res.conflict) return {done: true, advanced: res.advanced === true || res.generation === r.generation};
    return {done: true, moot: true};
  }
  // Rozlíšenie konfliktu pri CAS vlastnej dvojice. Hlava, ktorú nik nevlastní (operátorský re-enable
  // bump) alebo ktorá JE našou vlastnou revokáciou z minulého behu, je legitímne obnoviteľná: záznam
  // sa zahodí a ďalší pokus je čerstvý bootstrap. Len udelená cudzia hlava je dôkaz vytlačenia –
  // vtedy sa záznam otrávi (diagnostika) a hlava sa víťazovi NIKDY automaticky neukradne; rovnaký
  // pokus sa však neblokuje lokálne: operátorov re-enable (neudelená hlava) sa tak obnoví sám.
  async function resolveConflict(res, rec) {
    if (rec && rec.kind === 'revoked' && isServerGeneration(res.generation) && res.generation === rec.generation) {
      await writeRecord(null).catch(() => {});
      throw new Error('revokácia z minulého behu sa potvrdila – ďalší pokus zaregistruje novú epizódu');
    }
    if (!res.claimed) {
      await writeRecord(null).catch(() => {});
      throw new Error('epizóda zanikla posunom hlavy bez nového vlastníka (re-enable) – ďalší pokus zaregistruje novú');
    }
    const poison = {kind: 'conflict', generation: isServerGeneration(res.generation) ? res.generation : null, at: Math.round(now() * 1000) / 1000};
    await writeRecord(poison).catch(() => {});
    throw new Error('registrácia epizódy odmietnutá konfliktom – generáciu medzičasom vlastní iný producent; zber zastavený do zásahu operátora');
  }
  // Štrukturálna validita záznamu: známe tvary (alebo žiadny záznam). Poškodenie, cudzí tvar ani
  // chýbajúce povinné polia NIE SÚ „žiadny záznam“ – tichý bootstrap nad neznámym stavom by mohol
  // pôsobiť proti živej epizóde (krádež/vzkriesenie). Operátor takýto záznam preverí alebo zmaže.
  function wellFormed(r) {
    if (r === null || r === undefined) return true;
    if (!r || typeof r !== 'object') return false;
    if (r.kind === 'grant' || r.kind === 'pending' || r.kind === 'revoking') return !!valid(r, r.kind);
    if (r.kind === 'revoked' || r.kind === 'conflict') return isServerGeneration(r.generation) || r.generation === null;
    return false;
  }
  async function claimEpisode() {
    let r = null;
    try { r = readRecord(); } catch (e) {
      throw new Error('záznam epizódy sa nedá prečítať – bootstrap by mohol pôsobiť proti živej epizóde; prever state.json (' + (e && e.message || e) + ')');
    }
    if (!wellFormed(r))
      throw new Error('záznam epizódy je poškodený/cudzieho tvaru – bootstrap je zakázaný, kým ho operátor nepreverí alebo nezmaže');
    // Neuzavreté odvolanie z minulého behu sa dokončí skôr, než sa udelí čokoľvek nové. Po úspechu
    // ostáva doklad `revoked` (nie zmazanie): reštart pod hlavou = vlastná revokácia sa rozpozná
    // ako obnoviteľná, nie ako cudzie vytlačenie.
    const rv = valid(r, 'revoking');
    if (rv) {
      const done = await replayRevoke(rv);
      await writeRecord(done.moot ? null : {kind: 'revoked', generation: rv.generation,
                                            at: Math.round(now() * 1000) / 1000});
      r = null;
    }
    const pending = valid(r, 'pending');
    const saved = pending || (r && r.kind === 'grant' && !r.poisoned ? valid(r, 'grant') : null);
    if (saved) {
      // Replay vlastnej dvojice: pokračovanie tej istej epizódy (graceful reštart) alebo potvrdenie
      // strateného zápisu – NIKDY sa tu nemieňa token ani previous. Otrávený grant sa nereplayuje
      // (víťaz hlavy ho aj tak odmietne) – bootstrap zistí skutočný stav hlavy.
      const res = await cas(saved.previous, saved.claim);
      if (res.conflict) await resolveConflict(res, r);
      const grant = {kind: 'grant', generation: res.generation, previous: saved.previous, claim: saved.claim,
                     at: Math.round(now() * 1000) / 1000};
      await writeRecord(grant);         // trvalo uložiť PRED použitím – zlyhanie zápisu = epizóda sa nepoužije
      return {generation: res.generation, continued: !res.advanced};
    }
    // Prvý bootstrap: previous je hlava z ČERstvého plánu; zápis pending PRED CAS = reštart replayne
    // tú istú dvojicu. Konflikt = prehra súperenia o hlavu: zahodí sa a zopakuje s čerstvejším plánom
    // (bez vlastného grantu žiadne vytlačenie nedokazujeme – obnovenie je len bootstrap).
    const cur = planned();
    if (!isServerGeneration(cur)) throw new Error('bez čerstvého plánu brány sa epizóda neregistruje');
    // Hlava, o ktorej máme trvalý dôkaz, že ju vlastní cudzí producent (vytlačili nás), sa NIKDY
    // neukradne bootstrapom: CAS s previous = tá istá hlava by ju posunul a víťaza vyfencoval.
    // Blokuje sa len tá konkrétna generácia – posun hlavy (re-enable, víťazova nová epizóda) znamená,
    // že cudzia epizóda je mŕtva a registrácia je znova legitímna.
    if (r && r.kind === 'conflict' && isServerGeneration(r.generation) && r.generation === cur)
      throw new Error('generáciu ' + cur + ' vlastní iný producent (trvalý dôkaz vytlačenia) – zber zastavený, kým hlava stojí na jeho epizóde; operátor ju posunie re-enable');
    const rec = {kind: 'pending', generation: cur + 1, previous: cur, claim: randomToken(),
                 at: Math.round(now() * 1000) / 1000};
    await writeRecord(rec);
    const res = await cas(rec.previous, rec.claim);
    if (res.conflict) {
      if (res.claimed) {
        // Udelená cudzia hlava medzi plánom a CAS = vytlačenie počas registrácie: rovnaké fail closed
        // ako pri replayi (otrávený záznam je diagnostika; neudelená hlava by sa obnovila sama).
        const poison = {kind: 'conflict', generation: isServerGeneration(res.generation) ? res.generation : null,
                        at: Math.round(now() * 1000) / 1000};
        await writeRecord(poison).catch(() => {});
        throw new Error('registrácia epizódy prehrala súperenie o udelenú hlavu – vlastní ju iný producent; zber zastavený do zásahu operátora');
      }
      await writeRecord(null).catch(() => {});
      throw new Error('registrácia epizódy prehrala súperenie o hlavu generácie – pokus sa zopakuje s čerstvejším plánom');
    }
    const grant = {kind: 'grant', generation: res.generation, previous: rec.previous, claim: rec.claim,
                   at: Math.round(now() * 1000) / 1000};
    await writeRecord(grant);
    return {generation: res.generation, continued: false};
  }
  // Odvolanie epizódy je podmienený CAS posun čerstvým tokenom: hlava sa posunie LEN ak ňou stále je
  // generácia, ktorú odvolávame (novšiu epizódu nikdy nezrevokujeme). Zápis stavu prebieha PRED CAS,
  // stratená odpoveď sa replayne tou istou dvojicou; neuzavreté odvolanie dokončí najbližší claim.
  async function revokeEpisode(grantGen) {
    let r = null;
    try { r = readRecord(); } catch (_) { r = null; }
    const existing = valid(r, 'revoking');
    let rec;
    if (existing && existing.generation === grantGen) rec = existing;    // retry tej istej revokácie
    else {
      const src = valid(r, 'grant') || valid(r, 'pending');
      if (!src || src.generation !== grantGen) return {revoked: false, reason: 'no_grant'};
      // Token `revoke:<grant token>` je súčasť kontraktu s bránou: revokácia prejde len od vlastníka
      // grantu hlavy (cudzí token je conflict). Posun sa NEUKLADÁ ako grant – hlava zostáva neudelená
      // a reštart sa po vlastnom odvolaní obnoví bootstrapom (nie trvalým konfliktom).
      rec = {kind: 'revoking', generation: grantGen, previous: grantGen, claim: 'revoke:' + src.claim,
             at: Math.round(now() * 1000) / 1000};
      await writeRecord(rec);           // prebiehajúca revokácia je trvalá PRED pokusom o CAS
    }
    const res = await replayRevoke(rec);
    // Udelená revokácia sa zdokladuje (`revoked`): hlava = náš posun; reštart ho rozpozná ako vlastný
    // a obnoví sa bootstrapom, nie trvalým fail closed. Moot (hlava sa pohla inak) záznam zahodí.
    await writeRecord(res.moot ? null : {kind: 'revoked', generation: rec.generation,
                                         at: Math.round(now() * 1000) / 1000});
    return {revoked: true, moot: res.moot === true};
  }
  // Vytlačenie dokázané plánom (nesúhlas generácie = cudzia hlava): zber sa odovzdá bez CAS – hlava už
  // patrí víťazovi, nič nie je čo revokovať. Záznam sa prepíše dôkazom konfliktu: automatická krádež
  // hlavy je zakázaná až do zásahu operátora.
  async function forfeitEpisode(winnerGen) {
    const poison = {kind: 'conflict', generation: isServerGeneration(winnerGen) ? winnerGen : null,
                    at: Math.round(now() * 1000) / 1000};
    await writeRecord(poison).catch(() => {});
  }
  return {claimEpisode, revokeEpisode, forfeitEpisode};
}

export function createStakeLifecycle(deps) {
  const {
    base, say = () => {}, now = () => Date.now() / 1000,
    listTabs, closeTab, openBrowserSession, openTabSession,
    readState, writeState, resolveProxy, isOff = () => false, access = () => ({blocked: null}),
    // Plánovaná generácia brány: len DETEKCIA vytlačenia (vyššia = cudzia hlava). Bez čerstvého plánu
    // (null) sa nič nezatvára ani nerevokuje – oneskorenie/zlyhanie plánu je PAUZA, nie odvolanie.
    serverGen = () => null,
    // Či hlava generácie z čerstvého plánu nesie udelený grant. Default true = fail closed: bez dôkazu
    // o neudelenej hlave sa vyššia generácia považuje za cudzie vytlačenie.
    serverClaimed = () => true,
    // CAS registrácia/odvolanie epizódy (createEpisodeClaimer): jediný zdroj grantu aj jediná cesta
    // trvalého odvolania; obe sa volajú cez serializovaný reťazec, nikdy mimo neho.
    claimEpisode = async () => { throw new Error('žiadny registrátor epizódy – karta sa neotvorí'); },
    revokeEpisode = async () => ({revoked: false, reason: 'no_claimer'}),
    forfeitEpisode = async () => {},
    makeTab = s => ({s, closed: s.closed}),          // produkčne `s => new Tab(s)` z cdp.mjs
  } = deps;

  const lc = {
    generation: 0,          // číslo generácie zberu (posúva sa pri otvorení aj odvolaní)
    revokedAt: 0,           // čas posledného odvolania generácie (0 = nikdy)
    revokedServerGen: undefined,  // generácia servera, pod ktorou bolo naposledy odvolané (zber sa neobnoví pod tou istou)
    status: 'idle',         // idle | open | closed | uncertain
    lastError: '',
    stopProof: null,        // route: iba režim direct/proxy alebo null; presná trasa zostáva v lease
    phase: 'idle',          // idle | running | stopping | stopped | incomplete – pre lifecycle report bráne
    phaseAt: 0,             // čas vstupu do aktuálnej fázy
    episodeGen: null,       // generácia poslednej udelenej epizódy (CAS grant); pre koreláciu lifecycle reportov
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

  // Zatvorenie karty. revoke=true (zákaz/vypnutie/účtovníctvo): generácia sa ODVOLÁVA aj trvalo na bráne –
  // podmieneným CAS posunom pred samotným zatvorením, aby zachytenia z omrvinového okna nikdy neprešli.
  // revoke=false (zmena trasy, recyklácia, graceful shutdown): epizóda žije ďalej, pokračuje sa replayom.
  // STOP je potvrdený len vtedy, keď zmizol TARGET AJ KONTEXT; chyba/neistota = status 'uncertain', identitu
  // (lease) si DRŽÍME a enforce() skúša znova – bez nového povolenia sa nič neotvára, kým starý kontext žije.
  async function closeImpl(reason, {revoke = false} = {}) {
    const l = lease;
    if (l) lc.revokedServerGen = l.serverGen;   // diagnostika: posledná generácia, pod ktorou karta zhasla
    if (revoke) {
      lc.revokedAt = Math.max(lc.revokedAt, now()); lc.generation++;
      // Trvalé odvolanie na bráne: zlyhanie znamená len oneskorenie – stav prebieha v zázname epizódy
      // a dokončí ho najbližšia registrácia (alebo retry tu). Nikdy neblokuje samotné zatvorenie karty.
      if (l && isServerGeneration(l.serverGen)) await revokeEpisode(l.serverGen).catch(() => {});
    }
    lc.phase = 'stopping'; lc.phaseAt = now();
    if (!l) { lc.status = 'closed'; lc.phase = 'stopped'; lc.phaseAt = now(); return; }
    let err = null;
    for (let i = 0; l.targetId && i < CLOSE_TRIES; i++) {
      try { await closeTarget(l); err = null; break; }
      catch (e) { err = e; }
    }
    // Nezávisle od targetu požadujeme POTVRDENÉ zavretie kontextu (target preč ≠ kontext preč).
    let ctxGone = false;
    try { ctxGone = await disposeContext(l); } catch (e) { if (!err) err = e; }
    if (ctxGone) err = null;                 // kontext je preč ⇒ target aj jeho workre/podzdroje sú preč
    const route = l.proxy ? (l.proxy.enabled ? 'proxy' : 'direct') : null;
    if (!ctxGone || err) {
      lc.status = 'uncertain';
      lc.phase = 'incomplete'; lc.phaseAt = now();
      lc.lastError = err ? 'nepotvrdené zavretie karty a kontextu' : 'kontext sa nepodarilo potvrdene zavrieť';
      lc.stopProof = {at: now(), generation: l.generation, targetId: l.targetId, route,
        outcome: 'uncertain', error: lc.lastError};
      say('Stake: zastavenie karty sa nepodarilo potvrdiť (' + lc.lastError + ') – zastavenie je NEZARUČENÉ, skúšam znova.');
      throw new Error(lc.lastError);
    }
    closeLeaseSessions(l);
    lc.stopProof = {at: now(), generation: l.generation, targetId: l.targetId, route, outcome: 'closed'};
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
    // CAS registrácia epizódy je jediný zdroj grantu: udelenie sa potvrdí EŠTE PRED vytvorením kontextu,
    // aby žiadny target nevznikol bez platného grantu. Replay pokračuje v tej istej generácii (graceful
    // reštart), nový grant znamená novú epizódu. Po odvolaní záznam už neverí rovnakej generácii –
    // pokračovanie ju musí udeliť server znova (replay skončí konfliktom).
    const ep = await claimEpisode();    // zlyhanie = žiadny grant = žiadna karta (fail closed)
    const grant = ep.generation;
    if (!isServerGeneration(grant) || grant < 1) throw new Error('registrátor vrátil neplatnú generáciu epizódy – karta sa neotvára');
    // Pozn.: revokedServerGen je už len diagnostika hlásenia – CAS grant je jediná autorita pokračovania:
    // replay potvrdzuje pokračovanie, revoke hlavu posúva, cudzí vlastník je konflikt. Blokovať otvorenie
    // rovnakým číslom by znemožnilo legitímny graceful reštart (recyklácia/reštart bez odvolania).
    const proxy = resolveProxy();
    // Proxy fail-closed: chýbajúce tajomstvo alebo chyba konfigurácie = žiadna karta, nikdy nie priama cesta.
    if (proxy.enabled && (proxy.error || !proxy.chromeProxyServer))
      throw new Error('Proxy fail-closed (stake): ' + (proxy.error || 'missing_proxy_server'));
    const bs = await openBrowserSession();
    let targetId = null, browserContextId = null, session = null;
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
      // Zákaz/centrálne vypnutie mohlo prísť počas otvárania: overiť tesne predtým, než sa karta odovzdá.
      // Vytlačenie medzičasom nevadí: grant zostáva naviazaný na epizódu a enforce prípadné vytlačenie zavrie.
      const late = blockedReason();
      if (late) throw new Error('zber zakázaný (' + late + ')');
      let info = null;
      for (let i = 0; i < 20 && !info; i++) {
        info = (await listTabs(base)).find(t => t.id === targetId) || null;
        if (!info) await new Promise(r => setTimeout(r, 200));
      }
      if (!info) throw new Error('karta sa nenašla v zozname kariet');
      session = await openTabSession(info);
      const generation = lc.generation + 1;
      lease = {targetId, browserContextId, browserSession: bs, session, tab: await makeTab(session, proxy, grant),
        route: proxy.effectiveRoute || 'direct', info, generation, proxy, serverGen: grant};
      lc.generation = generation;
      lc.episodeGen = grant;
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
          // makeTab môže zlyhať po pripojení. Obe relácie zavrie až potvrdené upratanie.
          lease = {targetId, browserContextId, browserSession: bs, session, tab: null,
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
      closeLeaseSessions({session, browserSession: bs});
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
    // Vytlačenie je dokázané len VYŠŠOU generáciou čerstvého plánu: hlava už patrí víťazovi – karta sa
    // zavrie a epizóda sa ODOVZDÁ (žiadny revoke CAS: nie je čo revokovať; trvalý dôkaz konfliktu zabráni
    // automatickej krádeži hlavy). Oneskerený/nesediací plán transportne = PAUZA, nie odvolanie.
    let gen = null;
    try { gen = serverGen(); } catch (_) { gen = null; }
    if (isServerGeneration(gen) && gen > lease.serverGen) {
      let claimed = true;
      try { claimed = serverClaimed() !== false; } catch (_) { claimed = true; }
      if (claimed) {
        await forfeitEpisode(gen).catch(() => {});
        await closeImpl('vytlačenie generáciou ' + gen, {revoke: false}).catch(() => {});
      } else {
        // Hlava bez udeleného grantu = operátorský re-enable (nie cudzí producent): žiadny trvalý dôkaz
        // konfliktu. Karta zhasne (jej generácia je mŕtva tak či tak) a reštart sa obnoví bootstrapom.
        await closeImpl('posun hlavy bez vlastníka ' + gen, {revoke: false}).catch(() => {});
      }
      return;
    }
    // Zmena proxy trasy: karta na starej trase sa zavrie (bez odvolania – trasa nie je zákaz),
    // slučka ju otvorí znova na novej trase. Neznáma trasa (chyba) je fail-closed = zavrieť s odvolaním.
    let route = null;
    try { route = (resolveProxy() || {}).effectiveRoute || 'direct'; }
    catch (_) { await closeImpl('chyba proxy trasy', {revoke: true}).catch(() => {}); return; }
    if (route !== lease.route) await closeImpl('zmena trasy', {revoke: false}).catch(() => {});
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
    await closeImpl('shutdown', {revoke: false}).catch(() => {});   // graceful: epizóda žije, reštart pokračuje replayom
  });
  lc.lease = () => lease;
  // Neúplný lease je dôkaz vlastníctva pri upratovaní, nemá merateľnú reláciu.
  lc.resourceSession = () => lc.phase === 'running' && lease?.session && !lease.session.closed ? lease.session : null;
  lc.sampleResources = async (sampler, publish) => {
    const session = lc.resourceSession();
    if (!session) {
      sampler.reset();
      publish(null);
      return;
    }
    // Počas merania sa karta môže vymeniť. Aj chyba patrí iba pôvodnej relácii.
    const metrics = await sampler.sample(session).catch(() => null);
    if (session === lc.resourceSession()) publish(metrics);
  };
  return lc;
}
