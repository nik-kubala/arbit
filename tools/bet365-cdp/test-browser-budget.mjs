// Offline testy sieťového rozpočtu kariet (browser-budget.mjs): permit, echo kontrakt, oddelená telemetria
// pozadia a premietnutie centrálnej konfigurácie. Spustenie: node test-browser-budget.mjs
import assert from 'node:assert/strict';
import {BUDGET_SITES, DEFAULT_SITE_QUEUE_BUDGET, createBudgetPermit, networkPacedConfirmed, feedBackground, centralRateCfg, centralBlocked, admitType, siteQueueBudget, globalQueueBudget} from './browser-budget.mjs';
import {ResourceLedger} from './resource-ledger.mjs';

// Falošný regulátor s rovnakým rozhraním ako AdaptiveRate.pace: postupnosť výsledkov + záznam isOff volaní.
function fakeRate({grants = [true], hang = false} = {}) {
  const calls = [];
  return {
    calls,
    async pace(isOff) {
      calls.push(isOff);
      if (hang) await new Promise(() => {});
      return grants.length > 1 ? grants.shift() : grants[0];
    },
  };
}
const collector = (rate, {blocked = false} = {}) => ({
  adaptive: rate,
  stat: {requests: 0},
  blocked: () => blocked,
});

// ---------------------------------------------------------------- permit: admitnutie cez zdieľaný regulátor
{
  const rate = fakeRate();
  const col = collector(rate);
  const permit = createBudgetPermit({col, lost: () => false});
  assert.equal(await permit(), true);
  assert.equal(col.admitted, 1, 'admitnutá požiadavka sa počíta na kolektore');
  assert.equal(await permit(), true);
  assert.equal(col.admitted, 2);
  assert.equal(rate.calls.length, 2, 'každá požiadavka ide cez ten istý regulátor (žiadny druhý limiter)');
}

// permit: lost() zlyhá okamžite bez čakania na regulátor
{
  const rate = fakeRate({hang: true});
  const col = collector(rate);
  let lost = false;
  const permit = createBudgetPermit({col, lost: () => lost});
  lost = true;
  assert.equal(await permit(), false, 'stratená epizóda = požiadavka zlyhá');
  assert.equal(rate.calls.length, 0, 'pri lost sa regulátor ani nepýta');
  assert.equal(col.admitted || 0, 0);
}

// permit: regulátor odmietne (isOff/pauza v pace) = zlyhanie, fail closed
{
  const rate = fakeRate({grants: [false]});
  const col = collector(rate);
  const permit = createBudgetPermit({col, lost: () => false});
  assert.equal(await permit(), false);
  assert.equal(col.admitted || 0, 0, 'nepovolená požiadavka sa nezapočíta');
}

// permit: chýbajúci regulátor = fail closed (nikdy nepustiť nechránenú požiadavku)
{
  const col = {adaptive: null, stat: {requests: 0}, blocked: () => false};
  const permit = createBudgetPermit({col, lost: () => false});
  assert.equal(await permit(), false);
  const col2 = {stat: {requests: 0}, blocked: () => false};        // ani adaptive, ani limiter
  const permit2 = createBudgetPermit({col: col2, lost: () => false});
  assert.equal(await permit2(), false);
}

// permit: limiter fallback (tipos používa this.limiter namiesto this.adaptive)
{
  const rate = fakeRate();
  const col = {limiter: rate, stat: {requests: 0}, blocked: () => false};
  const permit = createBudgetPermit({col, lost: () => false});
  assert.equal(await permit(), true, 'kolektor s limiter (tipos) ide cez ten istý permit');
}

// permit: výnimka v pace = fail closed
{
  const col = {adaptive: {pace: async () => { throw new Error('boom'); }}, stat: {requests: 0}, blocked: () => false};
  const permit = createBudgetPermit({col, lost: () => false});
  assert.equal(await permit(), false, 'chyba permitu nesmie pustiť požiadavku');
}

// permit: strop čakajúcich – nad cap sa zahadzuje bez čakania
{
  const rate = fakeRate({hang: true});
  const col = collector(rate);
  const permit = createBudgetPermit({col, lost: () => false, cap: 3});
  const pending = [permit(), permit(), permit()];
  assert.equal(await permit(), false, 'nad strop čakajúcich sa požiadavka zahodí');
  assert.equal(await permit(), false);
  pending.length = 0;                                             // visiace povolenia nechávame visieť (test končí)
}

// permit: isOff predané regulátoru reaguje na blocked kolektora
{
  let isOffFn = null;
  const rate = {pace: async off => { isOffFn = off; return true; }};
  let blocked = false;
  const col = collector(rate, {});
  col.blocked = () => blocked;
  const permit = createBudgetPermit({col, lost: () => false});
  assert.equal(await permit(), true);
  assert.equal(typeof isOffFn, 'function');
  assert.equal(isOffFn(), false);
  blocked = true;
  assert.equal(isOffFn(), true, 'blokovaný kolektor zastaví čakanie v pace');
}

// permit + ledger (resource-ledger.mjs): bez potvrdeného a úplného účtovníctva nič nepustí;
// povolená požiadavka sa započíta presne raz a chýbajúci grant sa nedoplní.
{
  const rate = fakeRate();
  const col = collector(rate);
  const ledger = {ready: false, incomplete: null, granted: 0, grant() { this.granted++; }};
  const permit = createBudgetPermit({col, lost: () => false, ledger});
  assert.equal(await permit(), false, 'nepripravené účtovníctvo = fail closed');
  assert.equal(rate.calls.length, 0, 'bez účtovníctva sa regulátor ani nepýta');
  ledger.ready = true;
  assert.equal(await permit(), true);
  assert.equal(ledger.granted, 1, 'grant sa započíta raz');
  assert.equal(col.admitted, 1, 'kolektor počíta to isté povolenie');
  ledger.incomplete = 'uncontrolled_http:service_worker';
  assert.equal(await permit(), false, 'neúplné účtovníctvo = fail closed');
  assert.equal(ledger.granted, 1, 'odmietnutie grant nezvýši');
}

// ---------------------------------------------------------------- echo kontrakt networkPaced
{
  assert.equal(networkPacedConfirmed({networkPaced: true}), true);
  assert.equal(networkPacedConfirmed({}), false, 'kolektor bez echo = karta sa neotvorí');
  assert.equal(networkPacedConfirmed(null), false);
  assert.equal(networkPacedConfirmed({networkPaced: false}), false);
  assert.equal(networkPacedConfirmed({networkPaced: 'true'}), false, 'echo musí byť striktný boolean true');
}

// ---------------------------------------------------------------- oddelená telemetria pozadia
{
  const holder = {};
  const col = {admitted: 100, stat: {requests: 40}};
  feedBackground(holder, col, () => 1000);
  assert.equal(col.actualRps, undefined, 'prvá vzorka len zakladá základňu');
  col.admitted = 160; col.stat.requests = 55;
  feedBackground(holder, col, () => 1010);
  assert.ok(Math.abs(col.actualRps - 6) < 1e-9, 'celkový admitnutý tok 60/10 s');
  assert.ok(Math.abs(col.backgroundRps - 4.5) < 1e-9, 'pozadie = admitted − vlastné = (60−15)/10');
  // zmena kolektora (nová epizóda) resetuje vzorku – bez zmiešania čísel
  const col2 = {admitted: 5, stat: {requests: 5}};
  feedBackground(holder, col2, () => 1020);
  assert.equal(col2.backgroundRps, undefined);
  col2.admitted = 15; col2.stat.requests = 10;
  feedBackground(holder, col2, () => 1030);
  assert.ok(Math.abs(col2.backgroundRps - 0.5) < 1e-9, 'nová epizóda meria samostatne');
  // vlastné > admitted sa nestane; keby áno, pozadie je 0, nie záporné
  const col3 = {admitted: 10, stat: {requests: 20}};
  feedBackground(holder, col3, () => 2000);
  col3.admitted = 20; col3.stat.requests = 45;
  feedBackground(holder, col3, () => 2010);
  assert.equal(col3.backgroundRps, 0, 'pozadie nikdy nie je záporné');
  // chýbajúce stat.requests (starý kolektor) = vlastné 0, celý tok je „pozadie“ – len telemetria
  const col4 = {admitted: 10, stat: {}};
  feedBackground(holder, col4, () => 3000);
  col4.admitted = 20;
  feedBackground(holder, col4, () => 3010);
  assert.ok(Math.abs(col4.backgroundRps - 1) < 1e-9);
}

// ---------------------------------------------------------------- centralRateCfg: premietnutie stropov
{
  const central = {
    nike: {effective_ceiling_rps: 6, initial_rps: 2, enabled: true},
    doxxbet: {effective_ceiling_rps: 1.5, initial_rps: 1, enabled: true},
    fortuna: {effective_ceiling_rps: 4, initial_rps: 4, enabled: true},
    tipos: {effective_ceiling_rps: 10, initial_rps: 1, enabled: true},
    synottip: {effective_ceiling_rps: 1, initial_rps: 1, enabled: true},
    stake: {effective_ceiling_rps: 1, initial_rps: 1, enabled: true},
    tipsport: {effective_ceiling_rps: 1, initial_rps: 1, enabled: true},
  };
  const flat = centralRateCfg(central, 'nike', {nike_rps: 10, other: 1});
  assert.equal(flat.nike_hard_max_rps, 6);
  assert.equal(flat.nike_initial_rps, 2);
  assert.equal(flat.nike_adaptive_ceiling_rps, 6, 'počiatočné tempo nesmie obmedziť adaptívny strop');
  assert.equal(flat.other, 1, 'ostatné kľúče config.json ostávajú');
  // doxxbet sa v AdaptiveRate pýta na kľúč doxx – obe podoby musia byť vyplnené
  const fd = centralRateCfg(central, 'doxx', {});
  assert.equal(fd.doxx_hard_max_rps, 1.5);
  assert.equal(fd.doxxbet_hard_max_rps, 1.5);
  const fd2 = centralRateCfg(central, 'doxxbet', {});
  assert.equal(fd2.doxx_hard_max_rps, 1.5, 'aj keď sa zavolá s doxxbet');
  // initial nad eff sa zrezáva na eff
  const c2 = {nike: {effective_ceiling_rps: 1, initial_rps: 5, enabled: true}};
  assert.equal(centralRateCfg(c2, 'nike', {}).nike_initial_rps, 1);
  // zdroj bez položky v centrále = legacy kľúče bezo zmien (zákaz rieši centralBlocked, nie tempo)
  const raw = {nike_rps: 1};
  const without = {nike: central.nike};
  assert.equal(centralRateCfg(without, 'tipos', raw), raw);
  assert.equal(centralRateCfg(without, 'tipos', raw).tipos_hard_max_rps, undefined);
  // bez centrály = pôvodný objekt bezo zmien
  assert.equal(centralRateCfg(null, 'nike', raw), raw);
  // položka v centrále sa premietne
  assert.equal(centralRateCfg(central, 'stake', raw).stake_hard_max_rps, 1);
  // nulový/záporný strop = žiadne premietnutie (prístup zamietne centralBlocked)
  const c0 = {nike: {effective_ceiling_rps: 0, initial_rps: 0, enabled: false}};
  assert.equal(centralRateCfg(c0, 'nike', raw), raw);
}

// ---------------------------------------------------------------- centralBlocked: prístup podľa centrály
{
  const central = {
    nike: {enabled: true, effective_ceiling_rps: 6},
    stake: {enabled: false, effective_ceiling_rps: 1},
    tipos: {enabled: true, effective_ceiling_rps: 0},
  };
  assert.equal(centralBlocked(central, 'nike'), false);
  assert.equal(centralBlocked(central, 'stake'), true, 'enabled=false = zákaz');
  assert.equal(centralBlocked(central, 'tipos'), true, 'nulový efektívny strop = zákaz');
  assert.equal(centralBlocked(central, 'synottip'), true, 'zdroj bez položky v centrále = zákaz (žiadny legacy fallback)');
  // doxx/doxxbet mapovanie musí sedieť v oboch smeroch použitia
  assert.equal(centralBlocked({doxxbet: {enabled: true, effective_ceiling_rps: 1}}, 'doxx'), false);
  assert.equal(centralBlocked({doxxbet: {enabled: true, effective_ceiling_rps: 1}}, 'doxxbet'), false);
  assert.equal(centralBlocked({doxx: {enabled: true, effective_ceiling_rps: 1}}, 'doxxbet'), true, 'kľúč doxx v centrále neexistuje – doxxbet bez položky = zákaz');
}

// ---------------------------------------------------------------- zoznam zdrojov s rozpočtom
{
  for (const s of ['nike', 'doxxbet', 'fortuna', 'tipsport', 'tipos', 'synottip', 'stake', 'chance']) assert.ok(BUDGET_SITES.has(s), s);
  assert.ok(!BUDGET_SITES.has('bet365'), 'bet365 nemá per-source rozpočet (reference_only) – nie je v zozname');
  // Chance má vlastného kolektora (chance.mjs) – karta musí byť v BUDGET_SITES, inak by ownTabRaw
  // otvoril zdieľaný profil so skriptami stránky (scripts = !BUDGET_SITES.has(key), isolate = BUDGET_SITES.has(key)).
  assert.ok(BUDGET_SITES.has('chance'), 'Chance má kolektora – izolovaný kontext a zákaz skriptov cez BUDGET_SITES');
}


// ---------------------------------------------------------------- admitType: brána typov pred rozpočtom
{
  const mf = 'FRAME-1';
  // povolené: XHR/Fetch kolektora a navigácia hlavného rámcu
  assert.equal(admitType({resourceType: 'XHR'}, mf), true);
  assert.equal(admitType({resourceType: 'Fetch'}, mf), true);
  assert.equal(admitType({resourceType: 'Document', frameId: mf}, mf), true);
  // zamietnuté: dokumenty rámocov, podzdroje, prefetch/ping, websocket upgrade, neznáme typy
  assert.equal(admitType({resourceType: 'Document', frameId: 'OTHER'}, mf), false, 'iframe navigácia neminie rozpočet');
  assert.equal(admitType({resourceType: 'Document'}, mf), false, 'dokument bez frameId = fail closed');
  for (const t of ['Image', 'Stylesheet', 'Font', 'Script', 'Media', 'Prefetch', 'Ping', 'EventSource', 'WebSocket', ''])
    assert.equal(admitType({resourceType: t, frameId: mf}, mf), false, t + ' nie je potrebný pre zber');
  assert.equal(admitType(null, mf), false, 'neznámy typ = fail closed');
  // v child relácii rámca (mainFrameId = null) neprejde žiadny dokument
  assert.equal(admitType({resourceType: 'Document', frameId: 'X'}, null), false);
}

// ---------------------------------------------------------------- ledger: worker/WS zákaz alebo detekcia (zameraná regresia prijímača)
// Falošná CDP relácia: udalosti sa vystrelia ručne, send() sa tvári úspešne.
function fakeCdp() {
  const handlers = new Map(), sent = [];
  return {
    sent,
    on: (m, fn) => handlers.set(m, [...(handlers.get(m) || []), fn]),
    fire: (m, p, sid) => { for (const fn of handlers.get(m) || []) fn(p, sid); },
    send: async (method, params, timeout, sessionId) => {
      sent.push({method, params, sessionId: sessionId || null});
      if (method === 'Page.getFrameTree') return {frameTree: {frame: {id: 'MAIN'}}};
      if (method === 'Target.getTargets') return {targetInfos: []};
      return {};
    },
  };
}
const tick = () => new Promise(r => setTimeout(r, 0));

// Dve súbežné dávky, HTTP 429 a oneskorený koniec tela: žiadna medzera v účtovaní.
{
  const cdp = fakeCdp();
  const ledger = await new ResourceLedger().attach(cdp);
  const seen = [];
  let finish;
  const tab = {evaluateAsync: async expr => {
    seen.push(expr);
    if (expr === 'slow') await new Promise(resolve => { finish = resolve; });
    return expr;
  }};
  const slow = ledger.evaluate(tab, 'slow', 1000);
  for (let i = 0; i < 2048; i++) {
    cdp.fire('Network.requestWillBeSent', {requestId: i, request: {url: 'https://x.example/a'}, type: 'Fetch'});
    if (i !== 2047) cdp.fire('Network.loadingFinished', {requestId: i});
  }
  cdp.fire('Network.responseReceived', {requestId: 2047, type: 'Fetch', response: {status: 429}});
  const next = ledger.evaluate(tab, 'next', 1000);
  const last = ledger.evaluate(tab, 'last', 1000);
  await tick();
  assert.deepEqual(seen, ['slow']);
  finish();
  await slow;
  assert.equal(cdp.sent.some(m => m.method === 'Network.disable'), false);
  cdp.fire('Network.loadingFinished', {requestId: 2047});
  assert.deepEqual(await Promise.all([next, last]), ['next', 'last']);
  assert.deepEqual(cdp.sent.slice(-2).map(m => m.method), ['Network.disable', 'Network.enable']);
  assert.equal(ledger.http.completed, 2048);
  assert.equal(ledger.http.failed, 1);
  assert.equal(ledger.snapshot().network_resets, 1);
  assert.equal(cdp.sent.filter(m => m.method === 'Fetch.disable').length, 0);
  cdp.send = async () => { throw Error('disconnected'); };
  ledger.http.attempted += 2048;
  await assert.rejects(ledger.evaluate(tab, 'never', 1000), /network_reset/);
  assert.equal(ledger.incomplete, 'network_reset');
  assert.deepEqual(seen, ['slow', 'next', 'last']);
}

{
  const cdp = fakeCdp();
  const ledger = await new ResourceLedger().attach(cdp);
  let paced, enable;
  const col = collector({pace: () => new Promise(resolve => { paced = resolve; })});
  const permit = createBudgetPermit({col, ledger, lost: () => false});
  const waiting = permit();
  cdp.send = async method => {
    if (method === 'Network.enable') await new Promise(resolve => { enable = resolve; });
  };
  ledger.http.attempted = 2048;
  const tab = {evaluateAsync: async expr => expr};
  const next = ledger.evaluate(tab, 'next', 1000);
  await tick();
  paced(true);
  assert.equal(await waiting, false);
  assert.equal(await permit(), false);
  assert.equal(ledger.http.granted, 0);
  enable();
  assert.equal(await next, 'next');
  ledger.http.attempted += 2048;
  cdp.fire('Network.requestWillBeSent', {requestId: 7, request: {url: 'https://x.example/a'}, type: 'Fetch'});
  const stopped = ledger.evaluate(tab, 'never', 1000);
  ledger.detach();
  await assert.rejects(stopped, /detached/);
  assert.equal(ledger.ready, false);
  assert.equal(ledger.snapshot().network_resets, 1);
}

// (1) WebSocket handshake/stránkové spojenie: nikdy nevznikne pri zakázaných skriptoch; jeho existencia = stop
{
  const cdp = fakeCdp();
  const ledger = await new ResourceLedger().attach(cdp, {origin: 'https://x.example'});
  assert.equal(ledger.ready, true, 'čistá karta bez pozadia je pripravená');
  cdp.fire('Network.webSocketCreated', {url: 'wss://x.example/ws'});
  assert.equal(ledger.incomplete, 'uncontrolled_websocket', 'websocket spojenie = zdroj sa nesmie zbierať');
  assert.equal(ledger.ws.connections, 1);
}

// (2) worker/worklet target nášho zdroja: Fetch jeho HTTP nevie spoľahlivo admittovat – nekontrolovaný kontext
{
  const cdp = fakeCdp();
  const ledger = await new ResourceLedger().attach(cdp, {origin: 'https://x.example'});
  // dedičný service worker už existujúci v prehliadači (targetCreated/InfoChanged alebo getTargets)
  cdp.fire('Target.targetCreated', {targetInfo: {type: 'service_worker', url: 'https://x.example/sw.js'}});
  assert.equal(ledger.incomplete, 'uncontrolled_context:service_worker');
  // čistý ledger + auto-attach child targetu typu worker (za vypnutými skriptami nemá ako vzniknúť)
  const cdp2 = fakeCdp();
  const ledger2 = await new ResourceLedger().attach(cdp2, {origin: 'https://x.example'});
  cdp2.fire('Target.attachedToTarget', {targetInfo: {type: 'worker', targetId: 'W1'}, sessionId: 'S1'});
  assert.equal(ledger2.incomplete, 'uncontrolled_context:worker');
  await tick();
  assert.ok(!cdp2.sent.some(m => m.method === 'Runtime.runIfWaitingForDebugger' && m.sessionId === 'S1'),
    'nekontrolovaný worker sa NESPUSTÍ – žiadna jeho požiadavka neodíde');
  // cudzí worker iného zdroja (iný origin) sa pri shared/service detekcii ignoruje – netýka sa nás
  const cdp3 = fakeCdp();
  const ledger3 = await new ResourceLedger().attach(cdp3, {origin: 'https://x.example'});
  cdp3.fire('Target.targetCreated', {targetInfo: {type: 'shared_worker', url: 'https://ine.example/sw.js'}});
  assert.equal(ledger3.incomplete, null, 'cudzia sieť nie je náš kontext');
}

// (3) HTTP z worker kontextu: nekontrolovaná; z iframe kontextu sa rámcové HTTP ráta, nie workerové
{
  const cdp = fakeCdp();
  const ledger = await new ResourceLedger().attach(cdp, {origin: 'https://x.example'});
  cdp.fire('Target.attachedToTarget', {targetInfo: {type: 'worker', targetId: 'W1'}, sessionId: 'S1'});
  ledger.incomplete = null;                                     // izolujeme vetvu countRequest
  cdp.fire('Network.requestWillBeSent', {requestId: 'r1', frameId: 'MAIN', request: {url: 'https://x.example/a'}, type: 'XHR'}, 'S1');
  assert.equal(ledger.incomplete, 'uncontrolled_http:worker', 'XHR z workera je nekontrolovaný');
  assert.equal(ledger.http.uncontrolled, 1);
}

// (4) hlavný dokument: redirect/401/403/429 zastaví zberač pred prvým API fetchom; poddokumenty nie
{
  for (const [status, reason] of [[302, 'main_document_status:302'], [401, 'main_document_status:401'], [429, 'main_document_status:429'], [200, null]]) {
    const cdp = fakeCdp();
    const ledger = await new ResourceLedger().attach(cdp, {origin: 'https://x.example'});
    ledger.incomplete = null;
    cdp.fire('Network.responseReceived', {requestId: 'd1', frameId: 'MAIN', type: 'Document', response: {status}});
    assert.equal(ledger.incomplete, reason, 'dokument ' + status + ' -> ' + reason);
  }
  const cdp = fakeCdp();
  const ledger = await new ResourceLedger().attach(cdp, {origin: 'https://x.example'});
  ledger.incomplete = null;
  cdp.fire('Network.responseReceived', {requestId: 'x1', frameId: 'MAIN', type: 'XHR', response: {status: 429}});
  assert.equal(ledger.incomplete, null, 'XHR stavy učí kolektor, ledger ich nemieša do prístupu');
  assert.equal(ledger.http.failed, 1, 'zlyhanie sa stále účtuje');
}

// (5) child relácia rámca pri intercepte: iframe dokumenty zamietne brána bez permitu; XHR ide cez permit
{
  const cdp = fakeCdp();
  const rate = fakeRate();
  const col = collector(rate);
  const permit = createBudgetPermit({col, lost: () => false});
  const ledger = await new ResourceLedger().attach(cdp, {permit, origin: 'https://x.example'});
  cdp.fire('Fetch.requestPaused', {requestId: 'q1', resourceType: 'Document', request: {url: 'https://x.example/f'}}, 'S9');
  await tick();
  const fail = cdp.sent.find(m => m.method === 'Fetch.failRequest' && m.params.requestId === 'q1' && m.sessionId === 'S9');
  assert.ok(fail, 'iframe dokument zlyhá pred odoslaním');
  assert.equal(rate.calls.length, 0, 'zamietnutie typu nespotrebuje permit');
  cdp.fire('Fetch.requestPaused', {requestId: 'q2', resourceType: 'XHR', request: {url: 'https://x.example/api'}}, 'S9');
  await tick();
  assert.equal(rate.calls.length, 1, 'XHR rámca ide cez jediný permit zdroja');
  assert.ok(cdp.sent.some(m => m.method === 'Fetch.continueRequest' && m.params.requestId === 'q2' && m.sessionId === 'S9'));
}

// (6) bez permitu na child relácii sa nič nepokračuje (fail closed)
{
  const cdp = fakeCdp();
  const ledger = await new ResourceLedger().attach(cdp, {permit: null, origin: 'https://x.example'});
  cdp.fire('Fetch.requestPaused', {requestId: 'q3', resourceType: 'XHR', request: {url: 'https://x.example/api'}}, 'S9');
  await tick();
  assert.ok(cdp.sent.some(m => m.method === 'Fetch.failRequest' && m.params.requestId === 'q3'));
  assert.equal(ledger.incomplete, 'permit_missing:iframe');
}
// Regresia: null centrálna konfigurácia musí byť fail closed a CF-Mitigated challenge case-insensitive.
{
  assert.equal(centralBlocked(null, 'nike'), true);
  assert.equal(centralBlocked(undefined, 'stake'), true);
  const rl = new ResourceLedger();
  rl.checkMainDocument(200, {'CF-Mitigated': ' Challenge '});
  assert.ok(rl.incomplete && rl.incomplete.includes('challenge'), 'case-insensitive CF-Mitigated musí zastaviť zdroj');
}

// ---------------------------------------------------------------- per-site & global upload queue budgets (R20 Objective 1)
{
  const MIB = 1024 * 1024;
  assert.equal(DEFAULT_SITE_QUEUE_BUDGET.keep, 120);
  assert.equal(DEFAULT_SITE_QUEUE_BUDGET.bytes, 24 * MIB);
  assert.equal(DEFAULT_SITE_QUEUE_BUDGET.synottipBytes, 32 * MIB);
  assert.equal(DEFAULT_SITE_QUEUE_BUDGET.batchMaxBytes, 3 * MIB);
  assert.equal(DEFAULT_SITE_QUEUE_BUDGET.synottipBatchMaxBytes, 1536 * 1024);
  assert.equal(DEFAULT_SITE_QUEUE_BUDGET.minSiteBytes, 16 * MIB);
  assert.equal(DEFAULT_SITE_QUEUE_BUDGET.globalMaxBytes, 128 * MIB);

  const defNike = siteQueueBudget('nike');
  assert.deepEqual(defNike, {keep: 120, size: 30, bytes: 24 * MIB, batchMaxBytes: 3 * MIB});
  const defSyn = siteQueueBudget('SYNOTTIP');
  assert.deepEqual(defSyn, {keep: 120, size: 30, bytes: 32 * MIB, batchMaxBytes: 1536 * 1024});

  // Per-site override má prednosť pred globálnym kľúčom a bezpečne sa clampuje do RAM limitov.
  const custom = siteQueueBudget('stake', {
    upload_bytes: 20 * MIB,
    stake_upload_bytes: 10 * MIB,
    stake_upload_keep: 99999,
    stake_upload_batch_size: 0,
    stake_upload_batch_bytes: 20 * MIB,
  });
  assert.equal(custom.bytes, 10 * MIB);
  assert.equal(custom.keep, 1000, 'keep sa clampuje na 1000');
  assert.equal(custom.size, 1, 'batch size sa clampuje na >= 1');
  assert.equal(custom.batchMaxBytes, 10 * MIB, 'batchMaxBytes nesmie presiahnuť bytes fronty');

  const clamped = siteQueueBudget('nike', {nike_upload_bytes: 999 * MIB, nike_upload_batch_bytes: 10});
  assert.equal(clamped.bytes, 64 * MIB);
  assert.equal(clamped.batchMaxBytes, 256 * 1024);

  assert.deepEqual(globalQueueBudget(), {globalMaxBytes: 128 * MIB, minSiteBytes: 16 * MIB});
  const gLow = globalQueueBudget({upload_global_bytes: 1 * MIB, upload_min_site_bytes: 50 * MIB});
  assert.equal(gLow.globalMaxBytes, 32 * MIB, 'globalMaxBytes clamp >= 32 MiB');
  assert.equal(gLow.minSiteBytes, Math.floor((32 * MIB) / 6), 'minSiteBytes clamp <= globalMaxBytes / 6');
  const gHigh = globalQueueBudget({upload_global_bytes: 999 * MIB, upload_min_site_bytes: 20 * MIB});
  assert.equal(gHigh.globalMaxBytes, 256 * MIB, 'globalMaxBytes clamp <= 256 MiB');
  assert.equal(gHigh.minSiteBytes, 20 * MIB);
}

console.log('test-browser-budget.mjs: OK – sieťový rozpočet kariet overený offline');
