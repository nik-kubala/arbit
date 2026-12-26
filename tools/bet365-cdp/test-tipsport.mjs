// Verejný offline vstup pre Tipsport. Žiadny transport tohto testu neotvorí Chrome ani sieť.
import assert from 'node:assert/strict';
import {TipsportCollector, fetchExpression, TIPSPORT_ORIGIN, countMatches} from './tipsport.mjs';
import {listScan, detailScan, parseStart} from './tipsport-cells.mjs';
import {createPlanGate} from './plan.mjs';
import {tipsportRetries} from './tipsport-gateway.mjs';
import './test-tipsport-gateway.mjs';
import './test-tipsport-plan.mjs';
import './test-tipsport-schedule.mjs';
import './test-tipsport-scheduling-order.mjs';
import './test-tipsport-first-detail.mjs';
import './test-tipsport-exact.mjs';
import './test-tipsport-yield.mjs';
import './test-tipsport-unstick.mjs';
import './test-tipsport-r22.mjs';
import './test-tipsport-session-recovery.mjs';

let at = 1000, attempts = 0;
const markers = [];
let saved = {};
const d = {now: () => at, sleep: async ms => { at += ms / 1000; }, plan: () => ({disabled: []}),
  off: () => false, load: () => saved, save: patch => Object.assign(saved, patch), cfg: {},
  bookConfig: {effective_ceiling_rps: 10, initial_rps: .5, workers: 1},
  evalAsync: async () => { attempts++; return {s: 429, retry: '3600'}; },
  upload: async item => markers.push(item)};
const col = new TipsportCollector(d);
await col.runDiscovery();
await col.runDetail('8424987');
assert.equal(attempts, 1, 'po odmietnutí nesmie iná vrstva skúsiť ďalší dopyt');
assert.equal(markers.length, 1);
assert.equal(markers[0].data.status, 429);
assert.ok(col.blockedUntil >= 4600, 'požiadavka nesmie skrátiť Retry-After');
assert.deepEqual(saved.last_denial, {received_at: at, operation: 'discovery', method: 'POST',
  path: '/rest/offer/v2/offer', status: 429, retry_after_sec: 3600});
assert.ok(new TipsportCollector(d).blocked(), 'diagnostika nesmie po reštarte odblokovať zdroj');
console.log('Tipsport: vrstvy zdieľajú zákaz aj rozpočet.');

// Presmerovanie API endpointu (údržba/odchod z REST) je dôkaz odmietnutia, nie transientná chyba –
// nesmie sa opakovať ako bežná výpadková požiadavka (precedens Tipos 302 → offline.etipos.sk).
{
  let at2 = 2000;
  const markers2 = [];
  const saved2 = {};
  const d2 = {now: () => at2, sleep: async ms => { at2 += ms / 1000; }, plan: () => ({disabled: []}),
    off: () => false, load: () => saved2, save: patch => Object.assign(saved2, patch), cfg: {},
    bookConfig: {effective_ceiling_rps: 10, initial_rps: .5, workers: 1},
    evalAsync: async () => ({s: 'redirect'}),
    upload: async item => markers2.push(item)};
  const col2 = new TipsportCollector(d2);
  const r = await col2.runDiscovery();
  assert.equal(r.outcome, 'denied', 'presmerovanie = odmietnutie prístupu');
  assert.equal(markers2.length, 1);
  assert.equal(markers2[0].data.status, 'redirect');
  assert.equal(saved2.last_denial.status, 'redirect');
  assert.equal(saved2.last_denial.retry_after_sec, null, 'bez Retry-After hlavičky sa nič nedopočítava');
  assert.ok(col2.blocked(), 'po presmerovaní zber nestojí na mieste ani neopakuje dopyt');
  console.log('Tipsport: presmerovanie REST endpointu je odmietnutie, nie sieťová chyba.');
}

// --- odpovede z produkcie 6.12.2026: bezpečná diagnostika priamo zo stránky ---
{
  const real = {fetch: globalThis.fetch, location: globalThis.location};
  const inPage = async (status, headers, body) => {
    globalThis.location = {origin: TIPSPORT_ORIGIN, hostname: 'www.tipsport.sk'};
    globalThis.fetch = async () => new Response(body, {status, headers});
    try { return await (0, eval)(fetchExpression('/rest/offer/v2/offer?limit=3000', {limit: 1})); }
    finally { globalThis.fetch = real.fetch; globalThis.location = real.location; }
  };
  const json = {'Content-Type': 'application/json;charset=UTF-8'};
  assert.deepEqual(await inPage(401, {...json, 'cf-ray': 'a65e1520a92446d5-BTS'},
    '{"message":"Session (JSESSIONID/TOKEN) \'null\'/\'null\' not valid","id":"F0C3XF","statusCode":401,"errorCode":"SESSION_DOES_NOT_EXIST"}'),
  {s: 401, http_status: 401, retry: null, content_type: 'application/json', cf_ray: 'a65e1520a92446d5-BTS', error_code: 'SESSION_DOES_NOT_EXIST'});
  const limited = await inPage(429, {...json, 'Retry-After': '0'}, '{ "id": "007", "errors": [ { "code": "API_RATE_LIMIT_REACHED" } ] }');
  assert.deepEqual([limited.s, limited.retry, limited.error_code], [429, '0', 'API_RATE_LIMIT_REACHED']);
  // Kód chyby aj cf-ray sú nedôveryhodný vstup: mimo úzkeho tvaru sa zahodia, telo sa nikdy nevracia.
  const odd = await inPage(401, {...json, 'cf-ray': 'nie <ray>'}, '{"errorCode":"x\\"; drop","message":"secret"}');
  assert.deepEqual([odd.error_code, odd.cf_ray, odd.t], [null, null, undefined]);
  assert.equal((await inPage(403, {'Content-Type': 'text/html'}, '{"errorCode":"SESSION_DOES_NOT_EXIST"}')).error_code, null,
    'kód sa číta len z JSON odpovede');
  assert.equal((await inPage(403, {'cf-mitigated': 'challenge', 'Content-Type': 'text/html'}, '<html>')).s, 'challenge');
  console.log('Tipsport: stránka vracia len status, typ obsahu, cf-ray a overený aplikačný kód.');
}

// --- vypršaná relácia a aplikačný limit tempa (oba tvary doložené produkčnou odpoveďou 6.12.2026) ---
const FUTURE = new Date(Date.now() + 86400e3).toISOString();
const v2page = () => ({pagination: {page: 1, nextPage: false, limit: 3000, offset: 0},
  offerSuperSports: [{id: {superSportId: 20}, name: 'Hádzaná', matchesTotalCount: 1,
    tabs: [{matchView: '20', subTabs: [], offerCompetitionAnnuals: [{name: 'Liga', matches: [
      {id: 8424987, nameFull: 'A - B', dateClosed: FUTURE, inLive: false, superSportId: 20, competitionId: 100,
       competitionAnnualId: 6010, participantHome: 'A', participantVisiting: 'B', url: '/x', countEventTables: 1,
       oppRows: []}]}]}]}]});
const OK = () => ({s: 200, t: JSON.stringify(v2page()), retry: null});
const EXPIRED = {s: 401, http_status: 401, retry: null, content_type: 'application/json', cf_ray: 'a65e1520a92446d5-BTS', error_code: 'SESSION_DOES_NOT_EXIST'};
const LIMITED = {s: 429, http_status: 429, retry: '0', content_type: 'application/json', cf_ray: 'a65e20a09f9cc026-VIE', error_code: 'API_RATE_LIMIT_REACHED'};
function world(reply) {
  const w = {at: 10000, saved: {}, markers: [], sent: 0};
  // networkPaced ako v produkcii: tempo drží permit sieťovej vrstvy, kolektor sám nečaká.
  w.d = {now: () => w.at, sleep: async ms => { w.at += ms / 1000; }, plan: () => ({disabled: []}),
    off: () => false, load: () => w.saved, save: p => Object.assign(w.saved, p), cfg: {}, networkPaced: true,
    bookConfig: {effective_ceiling_rps: 10, initial_rps: 1, workers: 1},
    evalAsync: async () => { w.sent++; return reply(); },
    upload: async item => w.markers.push(item)};
  w.blocks = () => w.markers.filter(m => m.url.endsWith('/__surebet_blocked'));
  return w;
}
// R12: dobrú reláciu ukončil výpadok plánu, nie chyba pri otvorení karty.
{
  const w = world(OK);
  const gate = createPlanGate({now: w.d.now, requirePlan: true});
  w.d.off = () => gate.off('tipsport');
  const col = new TipsportCollector(w.d);
  assert.ok(gate.apply({at: w.at, disabled: []}));
  assert.equal((await col.runDiscovery()).outcome, 'ok');
  w.at += 35;
  const why = await col.run(w.d.off);
  assert.equal(w.sent, 1, 'bez plánu sa nezbiera');
  assert.equal(tipsportRetries(8, 35, why, !gate.ready(), col), 0);
  assert.equal(tipsportRetries(7, 35, why, true, new TipsportCollector(w.d)), 8);
  for (const reason of ['session', 'page', undefined])
    assert.equal(tipsportRetries(7, 35, reason, true, col), 8);
  assert.ok(gate.apply({at: w.at, disabled: ['tipsport']}));
  assert.ok(col.blocked());
  assert.equal(tipsportRetries(7, 35, why, !gate.ready(), col), 8);
  col.adaptive.backoff = w.at + 60;
  assert.equal(tipsportRetries(7, 35, why, true, col), 8);
  assert.equal(tipsportRetries(8, 600, 'page', false, col), 0);
}
// CDP vráti hodnotu priamo. Ani chybný výsledok Runtime.evaluate nesmie potvrdiť dáta.
for (const reply of [() => { throw Error('child exception'); }, () => null, () => undefined,
  () => 'bad', () => ({}), () => ({s: 200, t: v2page()}), () => ({s: '200', t: '{}'})]) {
  const w = world(reply);
  const c = new TipsportCollector(w.d);
  assert.equal((await c.runDiscovery()).outcome, 'transport');
  assert.equal(c.stat.ok, 0);
  assert.deepEqual(w.markers, []);
}
for (const [t, outcome] of [['{', 'invalid'], ['<html>challenge</html>', 'denied']]) {
  const w = world(() => ({s: 200, t}));
  const c = new TipsportCollector(w.d);
  assert.equal((await c.runDiscovery()).outcome, outcome);
  assert.equal(c.stat.ok, 0);
  assert.equal(w.blocks().length, outcome === 'denied' ? 1 : 0);
}
{
  const replies = [OK(), EXPIRED];
  const w = world(() => replies.shift());
  const col = new TipsportCollector(w.d);
  assert.equal((await col.runDiscovery()).outcome, 'ok');
  w.at += 900;
  const r = await col.runDetail('8424987');
  assert.equal(r.outcome, 'session_expired');
  assert.equal(col.exit, 'session', 'epizóda končí, main.mjs otvorí novú kartu /kurzy');
  assert.equal(w.blocks().length, 0, 'vypršaná relácia nie je zákaz – brána zdroj nezastaví');
  assert.ok(!col.blocked() && w.saved.last_denial === undefined);
  assert.deepEqual(w.saved.last_session_expired, {received_at: w.at, operation: 'detail', cf_ray: 'a65e1520a92446d5-BTS'});
  // Rovnaký 401 na čerstvej relácii (ešte žiadna úspešná odpoveď) = relácia sa nedá založiť: zákaz.
  const fresh = world(() => EXPIRED);
  const col2 = new TipsportCollector(fresh.d);
  assert.equal((await col2.runDiscovery()).outcome, 'denied');
  await col2.runDetail('8424987');
  assert.equal(fresh.sent, 1, 'po zákaze žiadna ďalšia požiadavka');
  assert.equal(fresh.blocks().length, 1);
  assert.deepEqual([fresh.saved.last_denial.status, fresh.saved.last_denial.error_code], [401, 'SESSION_DOES_NOT_EXIST']);
  assert.ok(col2.blocked() && col2.blockedUntil >= fresh.at + 1800);
  console.log('Tipsport: vypršaná relácia sa obnoví, 401 na novej relácii je zákaz.');
}
{
  // Dve súbežné odpovede toho istého nárazu sa rátajú raz; pauza ≥ 60 s aj pri Retry-After: 0.
  let release;
  const gate = new Promise(res => { release = res; });
  const w = world(async () => { await gate; return LIMITED; });
  const col = new TipsportCollector(w.d);
  const rate = col.rate;
  const both = Promise.all([col.runDetail('1'), col.runDetail('2')]);
  release();
  assert.deepEqual((await both).map(r => r.outcome), ['rate_limited', 'rate_limited']);
  assert.equal(w.blocks().length, 0, 'limit tempa nezastaví zdroj cez bránu');
  assert.deepEqual(w.saved.rate_limits, [w.at], 'súbežná odpoveď sa nepočíta druhýkrát');
  assert.equal(col.adaptive.snapshot().learned_limit_rps, rate * 0.9);
  assert.equal(col.adaptive.adjustments.length, 1, 'jedna brzda za jeden náraz');
  assert.ok(col.blocked());
  w.at += 59;
  assert.ok(col.blocked(), 'Retry-After: 0 nesmie skrátiť pauzu pod 60 s');
  w.at += 2;
  assert.ok(!col.blocked());
  assert.equal((await col.runDetail('3')).outcome, 'rate_limited', 'druhý limit za hodinu');
  // Limity staršie ako hodina sa nerátajú; tretí v rolling hodine je trvalý zákaz s dôkazom.
  w.at += 3600;
  assert.equal((await col.runDetail('4')).outcome, 'rate_limited');
  assert.equal(new TipsportCollector(w.d).rateLimits.length, 1, 'okno limitov prežije reštart a staré vypadnú');
  w.at = col.adaptive.backoff + 1;
  assert.equal((await col.runDetail('5')).outcome, 'rate_limited');
  w.at = col.adaptive.backoff + 1;
  assert.equal((await col.runDetail('6')).outcome, 'denied');
  assert.equal(w.blocks().length, 1);
  assert.deepEqual([w.blocks()[0].data.status, w.saved.last_denial.status, w.saved.last_denial.error_code], [429, 429, 'API_RATE_LIMIT_REACHED']);
  assert.ok(col.blockedUntil >= w.at + 1800);
  console.log('Tipsport: aplikačný limit tempa brzdí a učí strop; tretí za hodinu zastaví zdroj.');
}
// Regresia: poškodené nepoľové polia/null prvky v odpovediach a neplatný kalendárny dátum v parseStart nesmú spadnúť ani pretiecť.
{
  assert.equal(countMatches({offerSuperSports: 'bad'}), 0);
  assert.equal(countMatches({offerSuperSports: [null, {tabs: 'bad'}]}), 0);
  assert.deepEqual(listScan({offerSuperSports: 'bad'}).matches, []);
  assert.deepEqual(listScan({offerSuperSports: [{id: 16, tabs: [{subTabs: {}, offerCompetitionAnnuals: [{matches: [{id: 1, oppRows: {}}]}]}]}]}).matches.length, 1);
  assert.ok(detailScan({match: {id: 1, eventTables: 'bad'}}).cells.length === 0);
  assert.equal(parseStart('2026-99-99T99:99:99'), null);
  assert.equal(parseStart('2026-02-31T12:00:00'), null);
}

// Prune je drahý prechod katalógom; zdieľaný throttle platí aj pre súbežných workerov.
{
  const w = world(() => 503);
  const c = new TipsportCollector(w.d);
  c.deniedUntil = w.at + 10000;
  const prunes = [];
  c.matches.prune = now => prunes.push(now);
  await c.step();
  w.at += 30;
  await c.step();
  w.at += 30;
  await c.step();
  assert.deepEqual(prunes, [10000, 10060]);
  w.at += 60;
  await c.step();
  assert.deepEqual(prunes, [10000, 10060, 10120]);
}
