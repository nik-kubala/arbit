// Offline testy kolektora Chance (tools/bet365-cdp/chance.mjs) – žiadna sieť, syntetické odpovede.
// Spustenie: node tools/bet365-cdp/test-chance.mjs
import assert from 'node:assert/strict';
import test from 'node:test';
import {ChanceCollector, CHANCE_ORIGIN, LIST_PATH, listBody, detailPath, fetchExpression} from './chance.mjs';

// --- fake prostredie kolektora -----------------------------------------------------------------
// evalAsync nerozbaluje expresiu regexmi ani scannermi (escaping), ale podľa jednoznačných podreťazcov:
// LIST_PATH pre zoznam, '/rest/offer/v3/matches/' + ID pre detail, 'page\":2' pre druhú stránku tela.
// Predvolený cfg = platný centrálny rozpočet (inak je kolektor zámerne fail-closed a nič nevykoná).
const VALID_CENTRAL = {enabled: true, authoritative_source: 'bookmakers.json', operator_desired_max_rps: 1,
  authorized_max_rps: 1, effective_ceiling_rps: 1, technical_max_rps: 10};
function makeWorld(responses, {cfg = {bookmakers_central: VALID_CENTRAL}, plan = {wanted: {}, hot: {}},
    now0 = 1000000, loaded = null} = {}) {
  const calls = [], uploads = [], says = [], saves = [], sleeps = [];
  let now = now0;
  const d = {
    now: () => now,
    sleep: async ms => { sleeps.push(ms); },
    say: (...a) => says.push(a.join(' ')),
    cfg,
    load: () => loaded,
    save: patch => { saves.push(patch); },
    off: () => false,
    paused: () => false,
    networkPaced: true,
    plan: () => plan,
    upload: async item => { uploads.push(item); },
    evalAsync: async expr => {
      const isList = expr.includes(LIST_PATH);
      const isDetail = expr.includes('/rest/offer/v3/matches/');
      const id = isDetail ? (expr.includes('8834445') ? '8834445' : '8834443') : null;
      const page2 = expr.includes('page\\":2');
      calls.push({isList, isDetail, id, page2});
      const r = typeof responses === 'function'
        ? responses({isList, isDetail, id, page2}, calls.length)
        : (responses[isList ? 'list' : 'detail'] || {s: 0});
      if (r === undefined) return JSON.stringify({s: 0});
      return JSON.stringify(r);
    },
  };
  return {d, calls, uploads, says, saves, sleeps, advance: s => { now += s; }, get now() { return now; }};
}

const okList = (page, nextPage = false) => ({s: 200, t: JSON.stringify({offerSuperSports: [], pagination: {page, nextPage}})});
const okDetail = id => ({s: 200, t: JSON.stringify({match: {id: Number(id), eventTables: []}})});

// --- fetchExpression: origin check a tvar ---------------------------------------------------------
{
  const expr = fetchExpression('/x', null);
  assert.ok(expr.includes('location.origin !== "https://www.chance.sk"'), 'origin check na chance.sk');
  assert.ok(expr.includes('cf-mitigated'), 'detekcia CF challenge');
  assert.ok(!expr.includes('e: String'), 'raw výnimky sa neprenášajú do odpovede');
  assert.equal(detailPath(8834443), '/rest/offer/v3/matches/8834443?fromResults=false');
  assert.deepEqual(listBody({}), {results: false, highlightAnyTime: false, limit: 3000, order: 'DATESTART', matchViewFilters: [], withLive: false});
  assert.equal(listBody({page: 2}).page, 2, 'stránkovanie page=2 v tele');
  assert.ok(fetchExpression(LIST_PATH, listBody({page: 2})).includes('page\\":2'), 'page=2 sa dostane do expresie');
  console.log('  fetchExpression/listBody/detailPath: OK');
}

// --- discovery: stránkovanie nextPage ---------------------------------------------------------------
{
  const w = makeWorld(({isList, page2}, n) => {
    assert.ok(isList, 'discovery pýta len zoznam');
    return n === 1 ? okList(1, true) : okList(2, false);   // prvá stránka hlási nextPage
  });
  const c = new ChanceCollector(w.d);
  await c.discovery();
  assert.equal(w.calls.length, 2, 'nextPage=true -> druhá stránka');
  assert.ok(w.calls[1].page2, 'druhá požiadavka nesie page=2');
  assert.equal(w.uploads.filter(u => u.url.includes(LIST_PATH)).length, 2, 'obe stránky uploadnuté');
  const up = w.uploads[0];
  assert.equal(up.url, CHANCE_ORIGIN + LIST_PATH);
  assert.ok(Number.isFinite(up.captured_at) && Number.isFinite(up.started_at), 'časy v obálke');
  assert.deepEqual(up.body, listBody({page: 1}), 'telo prvej stránky v obálke');
  console.log('  discovery stránkovanie: OK');
}

// --- discovery končí pri nextPage=false --------------------------------------------------------------
{
  const w = makeWorld(() => okList(1, false));
  const c = new ChanceCollector(w.d);
  await c.discovery();
  assert.equal(w.calls.length, 1, 'jedna stránka pri nextPage=false');
  console.log('  discovery koniec zoznamu: OK');
}

// --- detail: upload len pri zhode ID; mismatch sa zahodí ------------------------------------------------
{
  const w = makeWorld(({isDetail, id}) => isDetail ? okDetail(id) : okList(1));
  const c = new ChanceCollector(w.d);
  await c.detail('8834443');
  assert.equal(w.uploads.filter(u => u.url.includes('/matches/')).length, 1, 'detail uploadnutý');
  const up = w.uploads.find(u => u.url.includes('/matches/'));
  assert.equal(up.url, CHANCE_ORIGIN + detailPath('8834443'));
  const before = w.uploads.length;
  w.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({match: {id: 999, eventTables: []}})});
  await c.detail('8834443');
  assert.equal(w.uploads.length, before, 'id mismatch sa neuploadne');
  assert.ok(c.stat.fail >= 1 && c.stat.err === 'bad_structure');
  console.log('  detail id poistka: OK');
}

// --- blok: 403/429/challenge/redirect/401 -> STOP + hlásenie bráne, žiadne ďalšie fetche ------------------
for (const status of [403, 429, 'challenge', 'redirect', 401]) {
  const w = makeWorld(() => ({s: status, retry: '120'}));
  const c = new ChanceCollector(w.d);
  const r = await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.equal(r, null, 'odmietnutie -> null');
  assert.ok(c.blocked(), 'zber stojí po ' + status);
  assert.ok(c.blockedUntil > w.now + 29 * 60, 'blok aspoň 30 min (' + status + ')');
  const rep = w.uploads.find(u => u.url.endsWith('/__surebet_blocked'));
  assert.ok(rep, 'hlásenie __surebet_blocked pre ' + status);
  assert.equal(String(rep.data.status), String(status));
  const denial = w.saves.map(s => s.last_denial).find(Boolean);
  assert.ok(denial && denial.status === String(status) && !('t' in denial), 'len bezpečná diagnostika v stave');
  const callsBefore = w.calls.length;
  await c.discovery();
  assert.equal(w.calls.length, callsBefore, 'počas bloku sa nepýta (' + status + ')');
}
console.log('  blok 403/429/challenge/redirect/401: OK');

// --- Retry-After sa rešpektuje aj nad 30 min ---------------------------------------------------------------
{
  const w = makeWorld(() => ({s: 429, retry: '7200'}));
  const c = new ChanceCollector(w.d);
  await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.ok(c.blockedUntil >= w.now + 7200, 'Retry-After 7200 s predĺži STOP nad 30 min');
}
{
  const w = makeWorld(() => ({s: 503, retry: '3600'}));
  const c = new ChanceCollector(w.d);
  await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.ok(c.adaptive.backoff >= w.now + 3600, '503 s Retry-After 3600 brzdí adaptívne tempo');
  assert.ok(c.blocked(), 'blocked() zahŕňa adaptívny backoff');
}
console.log('  Retry-After aj >30 min: OK');

// --- HTTP 200 s HTML telom = challenge -> bezpečne STOP ------------------------------------------------------
{
  const w = makeWorld(() => ({s: 200, t: '<!doctype html><html><body>Enable JavaScript</body></html>'}));
  const c = new ChanceCollector(w.d);
  const r = await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.equal(r, null, 'HTML namiesto JSON nie je dáta');
  assert.ok(c.blocked(), '200 + HTML -> challenge -> STOP');
  const rep = w.uploads.find(u => u.url.endsWith('/__surebet_blocked'));
  assert.ok(rep && String(rep.data.status) === 'challenge', 'hlásenie challenge bráne');
}
{
  const w = makeWorld(() => ({s: 200, t: 'toto nie je json'}));
  const c = new ChanceCollector(w.d);
  const r = await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.equal(r, null);
  assert.equal(c.stat.err, 'invalid_json', 'malformovaný JSON = invalid, nie challenge');
  assert.ok(!c.blocked(), 'malformovaný JSON nie je odmietnutie');
}
{
  const w = makeWorld(() => ({s: 200, t: JSON.stringify({foo: 1})}));
  const c = new ChanceCollector(w.d);
  const r = await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.equal(r, null);
  assert.equal(c.stat.err, 'bad_structure', 'chybná štruktúra zoznamu sa zahodí');
  assert.equal(w.uploads.length, 0, 'chybná štruktúra sa neuploadne');
}
console.log('  200-HTML challenge / invalid JSON / bad structure: OK');

// --- backoff PRED dispatchom discovery pri 503 (review P2) -----------------------------------------------------
{
  const w = makeWorld(() => ({s: 503}));
  const c = new ChanceCollector(w.d);
  await c.discovery();
  assert.equal(w.calls.length, 1);
  assert.ok(c.listRetryAt > w.now, 'zlyhanie naplánuje backoff');
  w.advance(30);
  await c.discovery();
  assert.equal(w.calls.length, 1, 'pred vypršaním backoffu sa discovery neposiela');
  w.advance(31);
  await c.discovery();
  assert.equal(w.calls.length, 2, 'po backoffe sa discovery skúsi znova');
}
{
  // run() so zmrazeným časom: zlyhaný discovery sa nesmie opakovať v tesnej slučke na každom kroku
  const w = makeWorld(() => ({s: 503}));
  const c = new ChanceCollector(w.d);
  let steps = 0;
  const why = await c.run(() => ++steps > 25);
  assert.equal(why, 'stopped');
  assert.equal(w.calls.length, 1, '25 krokov -> len 1 pokus o discovery (backoff pred dispatchom)');
}
console.log('  backoff pred dispatchom pri 503: OK');

// --- wrong host a page fail -> run končí 'page' -----------------------------------------------------------
{
  const w = makeWorld(() => ({s: -2, h: 'evil.example'}));
  const c = new ChanceCollector(w.d);
  for (let i = 0; i < 3; i++) await c.fetch(LIST_PATH, listBody({}), 'discovery');
  const why = await c.run(() => false);
  assert.equal(why, 'page', 'tri cudzie hosty -> page');
  assert.ok(c.disposed);
}
{
  const w = makeWorld(() => ({s: 0}));
  const c = new ChanceCollector(w.d);
  for (let i = 0; i < 8; i++) await c.fetch(LIST_PATH, listBody({}), 'discovery');
  const why = await c.run(() => false);
  assert.equal(why, 'page', '8 zlyhaní stránky -> page');
}
console.log('  wrongHost/pageFail fail-closed: OK');

// --- run: stopped() -> 'stopped'; bez platného rozpočtu žiadne fetche (fail closed) --------------------------
{
  const w = makeWorld(() => okList(1));
  const c = new ChanceCollector(w.d);
  const why = await c.run(() => true);
  assert.equal(why, 'stopped');
  assert.ok(c.disposed);
}
for (const [name, cfg] of [
  ['žiadna centrálna konfigurácia', {}],
  ['len legacy chance_rps (žiadny explicitný rozpočet)', {chance_rps: 0.5}],
  ['centrála bez effective_ceiling_rps', {bookmakers_central: {technical_max_rps: 10}}],
  ['centrála bez technical_max_rps (žiadny fallback 10)', {bookmakers_central: {effective_ceiling_rps: 1}}],
  ['nulový efektívny strop', {bookmakers_central: {effective_ceiling_rps: 0, technical_max_rps: 10}}],
]) {
  const w = makeWorld(() => okList(1), {cfg});
  const c = new ChanceCollector(w.d);
  assert.equal(c.hard, 0, name + ' -> hard 0');
  assert.equal(c.configured(), false, name + ' -> nekonfigurované');
  let n = 0;
  const why = await c.run(() => ++n > 3);
  assert.equal(why, 'stopped');
  assert.equal(w.calls.length, 0, name + ' -> žiadna požiadavka');
}
{
  const w = makeWorld(() => okList(1), {cfg: {bookmakers_central: {...VALID_CENTRAL, effective_ceiling_rps: 0.5, technical_max_rps: 10}}});
  const c = new ChanceCollector(w.d);
  assert.equal(c.hard, 0.5, 'hard = min(effective, technical)');
  assert.ok(c.configured());
}
console.log('  run stopped / fail-closed rozpočet: OK');

// --- run: normálny beh robí discovery + detaily z plánu ------------------------------------------------------
{
  const plan = {at: 1000000, wanted: {chance: ['8834443']}, hot: {chance: ['8834443']}};
  const w = makeWorld(({isDetail, id}) => isDetail ? okDetail(id) : okList(1), {plan});
  const c = new ChanceCollector(w.d);
  let steps = 0;
  const why = await c.run(() => ++steps > 40);
  assert.equal(why, 'stopped');
  assert.ok(w.calls.some(c2 => c2.isList), 'discovery prebehla');
  assert.ok(w.calls.some(c2 => c2.isDetail && c2.id === '8834443'), 'detail z plánu prebehol');
  assert.ok(w.uploads.some(u => u.url.includes('/matches/8834443')), 'detail uploadnutý');
  assert.ok(w.uploads.some(u => u.url.endsWith('/__surebet_state')), 'stavové hlásenie');
}
console.log('  run discovery+detail zo plánu: OK');

// --- observe feedback a žiadne dvojité počítanie admitted -------------------------------------------------------
{
  const w = makeWorld(() => okList(1));
  const c = new ChanceCollector(w.d);
  await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.ok(c.adaptive.n >= 1, 'výsledok ide do AdaptiveRate.observe');
  assert.equal(c.admitted, undefined, 'kolektor neinkrementuje admitted (robí to sieťový permit)');
  assert.equal(c.stat.requests, 1, 'vlastné požiadavky sa počítajú v stat.requests');
}
{
  const w = makeWorld(() => ({s: 503, retry: '120'}));
  const c = new ChanceCollector(w.d);
  await c.fetch(LIST_PATH, listBody({}), 'discovery');
  assert.ok(c.adaptive.paused(), 'transient s Retry-After brzdí adaptívne tempo (observe feedback)');
}
console.log('  observe feedback / admitted: OK');

// --- learned state sa zachová (save je merge; kolektor neprepisuje adaptive_rate) --------------------------------
{
  const w = makeWorld(() => ({s: 403}), {loaded: {blockedUntil: 1000000 + 600, adaptive_rate: {current: 0.5, backoff: 0}}});
  const c = new ChanceCollector(w.d);
  assert.ok(c.blocked(), 'uložený blockedUntil sa načíta');
  assert.equal(c.adaptive.current, 0.5, 'naučené tempo sa načíta z adaptive_rate');
  await c.fetch(LIST_PATH, listBody({}), 'discovery');
  const mine = w.saves.filter(s => 'last_denial' in s);
  assert.ok(mine.length >= 1 && mine.every(s => !('adaptive_rate' in s)),
    'vlastný save neprepisuje adaptive_rate (merge v collectorState zachová learned state)');
}
console.log('  learned state preserved: OK');

// --- hot cieľ primeraný tempu; wanted mimo top 60 hot nehladujú ------------------------------------------------
{
  const hotIds = Array.from({length: 60}, (_, i) => 'H' + i);
  const plan = {at: 1000000, wanted: {chance: ['W1']}, hot: {chance: hotIds}};
  const w = makeWorld(() => okList(1), {plan, cfg: {bookmakers_central: {...VALID_CENTRAL, effective_ceiling_rps: 0.1}}});
  const c = new ChanceCollector(w.d);
  const now = w.now;
  for (const id of hotIds) c.lastDetail.set(id, now - 20);   // hot obnovené pred 20 s
  assert.equal(c.nextDetail(), 'W1', 'pri tempe 0,1/s je cieľ hot ~605 s – wanted W1 (45 s stupeň) má prednosť');
  c.lastDetail.set('W1', now);
  assert.equal(c.nextDetail(), null, 'hot s cieľom primeraným tempu nie je due po 20 s (žiadne hladovanie wanted)');
}
{
  // stupeň wanted sa počíta podľa indexu VO WANTED, nie v spojenom zozname s hot
  const hotIds = Array.from({length: 60}, (_, i) => 'H' + i);
  const plan = {at: 1000000, wanted: {chance: ['W1']}, hot: {chance: hotIds}};
  const w = makeWorld(() => okList(1), {plan});
  const c = new ChanceCollector(w.d);
  const now = w.now;
  for (const id of hotIds) c.lastDetail.set(id, now);       // hot čerstvé
  c.lastDetail.set('W1', now - 100);                        // W1 je prvý vo wanted -> stupeň 45 s
  assert.equal(c.nextDetail(), 'W1', 'wanted[0] má stupeň 45 s aj pri 60 hot (nie 360 s zo spojeného indexu)');
}
console.log('  hot/wanted interleaving: OK');

test('60 s backoff reaguje na STOP, vypnutie aj neúplný ledger', async () => {
  for (const reason of ['stop', 'off', 'incomplete']) {
    const w = makeWorld(() => okList(1));
    const col = new ChanceCollector(w.d);
    col.failStreak = 3;
    const state = {};
    w.d.off = () => state.off;
    const start = w.now;
    w.d.sleep = async ms => { w.advance(ms / 1000); state[reason] = true; };
    const result = await col.run(() => state.stop || w.d.off() || state.incomplete);
    assert.equal(result, 'stopped');
    assert.ok(w.now - start <= 0.5, reason);
    assert.equal(w.calls.length, 0);
  }
});

test('backoff zostane plných 60 s pred odoslaním detailu', async () => {
  const plan = {wanted: {chance: ['8834443']}};
  const w = makeWorld(({id}) => okDetail(id), {plan});
  const col = new ChanceCollector(w.d);
  col.failStreak = 3;
  const start = w.now;
  w.d.sleep = async ms => w.advance(ms / 1000);
  await col.run(() => w.calls.length || w.now - start > 61);
  assert.equal(w.now - start, 60);
  assert.equal(w.calls.length, 1);
  assert.equal(w.calls[0].isDetail, true);
});

test('60 hot a 983 wanted pri 1/s: opakovaná obnova aj pokrok pri trvalej záťaži', () => {
  const hot = Array.from({length: 60}, (_, i) => `H${i}`);
  const wanted = Array.from({length: 983}, (_, i) => `W${i}`);
  const plan = {hot: {chance: hot}, wanted: {chance: [...hot, ...wanted]}};
  const w = makeWorld({}, {plan});
  const col = new ChanceCollector(w.d);
  const seen = new Map();
  for (let t = 0; t < 4200; t++) {
    plan.at = w.now;
    const id = col.nextDetail();
    assert.ok(id);
    if (seen.has(id)) assert.ok(t - seen.get(id) >= 30);
    col.lastDetail.set(id, w.now);
    col.attempt.set(id, w.now);
    seen.set(id, t);
    if (t >= 120) {
      assert.ok(hot.every(h => seen.has(h) && t - seen.get(h) <= 120), `hot v čase ${t}`);
    }
    if (t === 1199) assert.ok(wanted.filter(h => seen.has(h)).length >= 240);
    w.advance(1);
  }
  assert.ok(wanted.every(id => seen.has(id)));
});
