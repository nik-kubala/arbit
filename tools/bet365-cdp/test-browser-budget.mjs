// Offline testy sieťového rozpočtu kariet (browser-budget.mjs): permit, echo kontrakt, oddelená telemetria
// pozadia a premietnutie centrálnej konfigurácie. Spustenie: node test-browser-budget.mjs
import assert from 'node:assert/strict';
import {BUDGET_SITES, createBudgetPermit, networkPacedConfirmed, feedBackground, centralRateCfg, centralBlocked} from './browser-budget.mjs';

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
  for (const s of ['nike', 'doxxbet', 'fortuna', 'tipsport', 'tipos', 'synottip', 'stake']) assert.ok(BUDGET_SITES.has(s), s);
  assert.ok(!BUDGET_SITES.has('bet365'), 'bet365 nemá per-source rozpočet (reference_only) – nie je v zozname');
  assert.ok(!BUDGET_SITES.has('chance'), 'Chance nie je zberaný (403 denial); bez kolektora nemá čo chrániť');
}

console.log('test-browser-budget.mjs: OK – sieťový rozpočet kariet overený offline');
