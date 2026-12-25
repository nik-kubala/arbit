// Offline testy kolektora Chance (tools/bet365-cdp/chance.mjs) – žiadna sieť, syntetické odpovede.
// Spustenie: node tools/bet365-cdp/test-chance.mjs
import assert from 'node:assert/strict';
import {ChanceCollector, CHANCE_ORIGIN, LIST_PATH, listBody, detailPath, fetchExpression} from './chance.mjs';

// --- fake prostredie kolektora -----------------------------------------------------------------
// evalAsync nerozbaluje expresiu regexmi ani scannermi (escaping), ale podľa jednoznačných podreťazcov:
// LIST_PATH pre zoznam, '/rest/offer/v3/matches/' + ID pre detail, 'page\":2' pre druhú stránku tela.
function makeWorld(responses, {cfg = {}, plan = {wanted: {}, hot: {}}, now0 = 1000000} = {}) {
  const calls = [], uploads = [], says = [];
  let now = now0;
  const d = {
    now: () => now,
    sleep: async () => {},
    say: (...a) => says.push(a.join(' ')),
    cfg,
    load: () => null,
    save: () => {},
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
        : (responses[isList ? 'list' : 'detail'] || {s: 0, e: 'TimeoutError'});
      if (r === undefined) return JSON.stringify({s: 0, e: 'TimeoutError'});
      return JSON.stringify(r);
    },
  };
  return {d, calls, uploads, says, advance: s => { now += s; }, get now() { return now; }};
}

const okList = (page, nextPage = false) => ({s: 200, t: JSON.stringify({offerSuperSports: [], pagination: {page, nextPage}})});
const okDetail = id => ({s: 200, t: JSON.stringify({match: {id: Number(id), eventTables: []}})});

// --- fetchExpression: origin check a tvar ---------------------------------------------------------
{
  const expr = fetchExpression('/x', null);
  assert.ok(expr.includes('location.origin !== "https://www.chance.sk"'), 'origin check na chance.sk');
  assert.ok(expr.includes('cf-mitigated'), 'detekcia CF challenge');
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
  assert.ok(c.stat.fail >= 1);
  console.log('  detail id poistka: OK');
}

// --- blok: 403/429/challenge -> 30 min stop + hlásenie bráne, žiadne ďalšie fetche ------------------------
for (const status of [403, 429, 'challenge', 'redirect', 401]) {
  const w = makeWorld(() => ({s: status, retry: '120'}));
  const c = new ChanceCollector(w.d);
  const r = await c.fetch(LIST_PATH, listBody({}));
  assert.equal(r, null, 'odmietnutie -> null');
  assert.ok(c.blocked(), 'zber stojí po ' + status);
  assert.ok(c.blockedUntil > w.now + 29 * 60, 'blok 30 min');
  const rep = w.uploads.find(u => u.url.endsWith('/__surebet_blocked'));
  assert.ok(rep, 'hlásenie __surebet_blocked pre ' + status);
  assert.equal(String(rep.data.status), String(status));
  const callsBefore = w.calls.length;
  await c.discovery();
  assert.equal(w.calls.length, callsBefore, 'počas bloku sa nepýta (' + status + ')');
}
console.log('  blok 403/429/challenge/redirect/401: OK');

// --- wrong host a page fail -> run končí 'page' -----------------------------------------------------------
{
  const w = makeWorld(() => ({s: -2, h: 'evil.example'}));
  const c = new ChanceCollector(w.d);
  const why = await c.run(() => false);
  assert.equal(why, 'page', 'tri cudzie hosty -> page');
  assert.ok(c.disposed);
}
{
  const w = makeWorld(() => ({s: 0, e: 'TimeoutError'}));
  const c = new ChanceCollector(w.d);
  const why = await c.run(() => false);
  assert.equal(why, 'page', '8 zlyhaní stránky -> page');
}
console.log('  wrongHost/pageFail fail-closed: OK');

// --- run: stopped() -> 'stopped'; nekonfigurovaný centrál -> žiadne fetche ---------------------------------
{
  const w = makeWorld(() => okList(1));
  const c = new ChanceCollector(w.d);
  const why = await c.run(() => true);
  assert.equal(why, 'stopped');
  assert.ok(c.disposed);
}
{
  // centrála s effective_ceiling_rps=0 -> zber vypnutý (fail closed), žiadna požiadavka
  const w = makeWorld(() => okList(1), {cfg: {bookmakers_central: {effective_ceiling_rps: 0, technical_max_rps: 10}}});
  const c = new ChanceCollector(w.d);
  assert.equal(c.configured(), false);
  let n = 0;
  const why = await c.run(() => ++n > 3);
  assert.equal(why, 'stopped');
  assert.equal(w.calls.length, 0, 'nekonfigurovaný zber sa nepýta');
}
console.log('  run stopped/nekonfigurovaný: OK');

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

// --- legacy tempo: chance_rps z config.json -------------------------------------------------------------------
{
  const w = makeWorld(() => okList(1), {cfg: {chance_rps: 0.5}});
  const c = new ChanceCollector(w.d);
  assert.equal(c.hard, 0.5);
  assert.ok(c.configured());
}
console.log('  legacy chance_rps: OK');

console.log('chance.mjs: všetky testy OK');
