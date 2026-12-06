// Natívny Tipsport transport: len localhost atrapy, žiadny reálny server, žiadne Chrome.
// Dôkazy: anonymita + identita hlavičiek, allowlist publikovanej ponuky, 3xx/výzva/4xx/429 fail closed,
// zdielaný rozpočet (jediný AdaptiveRate tempuje každú natívnu požiadavku), koncový zber v2/detail cez zberač.
import assert from 'node:assert/strict';
import http from 'node:http';
import {createNativeTransport, USER_AGENT} from './tipsport-native.mjs';
import {TipsportCollector, LIST_PATH, detailPath} from './tipsport.mjs';

const FUTURE = new Date(Date.now() + 86400e3).toISOString();
const v2page = () => ({pagination: {page: 1, nextPage: false, limit: 3000, offset: 0},
  offerSuperSports: [{id: {superSportId: 20}, name: 'Hádzaná', matchesTotalCount: 1,
    tabs: [{matchView: '20', subTabs: [], offerCompetitionAnnuals: [{name: 'Liga', matches: [
      {id: 8424987, nameFull: 'A - B', dateClosed: FUTURE, inLive: false, superSportId: 20, competitionId: 100,
       competitionAnnualId: 6010, participantHome: 'A', participantVisiting: 'B', url: '/x', countEventTables: 1,
       oppRows: []}]}]}]}]});
const detail = () => ({match: {id: 8424987, inLive: false, nameFull: 'A - B', dateClosed: FUTURE, superSportId: 20,
  competitionId: 100, eventTables: [{id: 't1', name: 'T1', boxes: [{id: 'b1', name: null,
    cells: [{id: 1001, eventId: 5001, odd: 1.9, active: true, oppNumber: '1'}]}]}],
  eventTableGroups: [{groupId: 'GROUP_ALL', tableIds: ['t1']}]}});

async function serve(handler) {
  const hits = [];
  const srv = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', c => chunks.push(c));
    req.on('end', () => {
      const rec = {method: req.method, url: req.url, headers: req.headers, body: Buffer.concat(chunks).toString()};
      hits.push(rec);
      handler(rec, res);
    });
  });
  await new Promise(r => srv.listen(0, '127.0.0.1', r));
  const origin = `http://127.0.0.1:${srv.address().port}`;
  return {hits, origin, close: () => { srv.closeAllConnections(); srv.close(); }};
}
const json = (res, obj, status = 200, extra = {}) => {
  res.writeHead(status, {'Content-Type': 'application/json', ...extra});
  res.end(JSON.stringify(obj));
};

// --- šťastná cesta: hlavičky hovoria pravdu, žiadne cookies, telo POST je JSON ---
{
  const {hits, origin, close} = await serve((req, res) => json(res, {ok: true}, 200, {'Set-Cookie': 'trap=1'}));
  const t = createNativeTransport({origin});
  const first = JSON.parse(await t(LIST_PATH, {limit: 3000}, 6e6));
  assert.equal(first.s, 200);
  assert.deepEqual(JSON.parse(first.t), {ok: true});
  const h = hits[0].headers;
  assert.equal(h['user-agent'], USER_AGENT, 'jednotná poctivá identita kolektora');
  assert.equal(h.accept, 'application/json');
  assert.equal(h['content-type'], 'application/json');
  assert.equal(h.cookie, undefined, 'žiadne cookies');
  assert.equal(h.referer, undefined, 'žiadne napodobňovanie prehliadača');
  assert.ok(!h['accept-language'] || h['accept-language'] === '*', 'žiadna napodobnená lokalizácia prehliadača (' + h['accept-language'] + ')');
  assert.ok(!/mozilla|chrome|safari/i.test(h['user-agent']), 'identita sa nevydáva za prehliadač');
  assert.deepEqual(JSON.parse(hits[0].body).limit, 3000);
  const second = JSON.parse(await t(detailPath('8424987'), null, 6e6));
  assert.equal(second.s, 200);
  assert.equal(hits[1].headers.cookie, undefined, 'Set-Cookie z odpovede sa nikdy nevracia');
  assert.equal(hits[1].method, 'GET');
  assert.ok(hits[0].url.startsWith('/rest/offer/v2/offer'), 'len publikovaná cesta');
  close();
  console.log('Tipsport-native: anonymita, identita a publikované cesty držia.');
}

// --- allowlist: cesta mimo /rest/offer/ sa odmietne lokálne, sieť sa neotvorí ---
{
  const {hits, origin, close} = await serve((req, res) => json(res, {}));
  const t = createNativeTransport({origin});
  for (const bad of ['/rest/offer/../secret', '/rest/other/x', '/login', '//evil.com/x', 'rest/offer/x', 'https://x/']) {
    const r = JSON.parse(await t(bad, null, 6e6));
    assert.equal(r.s, -4, 'mimo ponuky: ' + bad);
  }
  assert.equal(hits.length, 0, 'žiadna sieťová požiadavka pre neplatnú cestu');
  close();
  console.log('Tipsport-native: mimo publikovanej ponuky sa nevysiela nič.');
}

// --- fail closed: 3xx/401/403/407/429/výzva sa vracajú ako dôkaz, nikdy nie follow-up ---
{
  const plan = [
    [302, {'Location': 'http://offline.example/', 'Retry-After': '900'}, 'redirect'],
    [401, {}, 401], [403, {}, 403], [407, {}, 407], [429, {'Retry-After': '3600'}, 429],
  ];
  const {hits, origin, close} = await serve((req, res) => {
    const [status, extra] = plan[Math.min(hits.length - 1, 4)] || [500, {}];
    json(res, {}, status, extra);
  });
  const t = createNativeTransport({origin});
  for (const [status, extra, want] of plan) {
    const r = JSON.parse(await t(LIST_PATH, null, 6e6));
    assert.equal(r.s, want, `stav ${status} -> ${want}`);
    if (want === 'redirect') assert.equal(r.retry, '900', 'Retry-After z presmerovania prechádza');
    if (want === 429) assert.equal(r.retry, '3600');
  }
  assert.ok(hits.every(h => h.url.startsWith('/rest/offer/')), 'žiadne sledovanie presmerovania na iný host');
  close();
  // Po odmietnutí sa nesmie opakovať ani jediný dopyt: server ráta každý hit, klient odpoveď len prenáša.
  const s407 = await serve((req, res) => { res.writeHead(407); res.end('x'); });
  const t407 = createNativeTransport({origin: s407.origin});
  assert.equal(JSON.parse(await t407(LIST_PATH, null, 6e6)).s, 407, '407 je presný dôkaz odmietnenia (nie maskovaný)');
  assert.equal(JSON.parse(await t407(LIST_PATH, null, 6e6)).s, 407, 'bez skrytého retry vo vnútri klienta');
  assert.equal(s407.hits.length, 2, 'každá požiadavka je zámer volajúceho – klient sám neopakuje nič');
  s407.close();
  // výzva: cf-mitigated hlavička aj pri 200, HTML údržba
  const s2 = await serve((req, res) => json(res, {}, 200, {'cf-mitigated': 'challenge'}));
  const t2 = createNativeTransport({origin: s2.origin});
  assert.equal(JSON.parse(await t2(LIST_PATH, null, 6e6)).s, 'challenge', 'cf-mitigated = výzva');
  s2.close();
  console.log('Tipsport-native: 3xx/401/403/407/429/výzva sú dôkaz odmietnenia, nie retry.');
}

// --- sieťová chyba a veľké telo: prechodné odmietnutie, nie panika ---
{
  const t = createNativeTransport({origin: 'http://127.0.0.1:1'});
  const r = JSON.parse(await t(LIST_PATH, null, 6e6));
  assert.equal(r.s, 0, 'nedostupný server je prechodná chyba');
  assert.ok(r.e, 'chyba nesie názov');
  const big = await serve((req, res) => {
    res.writeHead(200, {'Content-Type': 'application/json'});
    // telo sa posiela pomaly v kúskoch; klient musí čítanie prerušiť hneď po prekročení limitu
    const iv = setInterval(() => { try { res.write('x'.repeat(200)); } catch (_) {} }, 15);
    res.socket.on('close', () => clearInterval(iv));
    res.on('close', () => clearInterval(iv));
  });
  const t2 = createNativeTransport({origin: big.origin});
  const rBig = JSON.parse(await t2(LIST_PATH, null, 100));
  assert.equal(rBig.s, -3, 'príliš veľké telo sa odmietne počas čítania, nie až po nom');
  big.close();
  // gzip sa dekóduje a limit platí na dekódovaný obsah
  const zlib = await import('node:zlib');
  const gz = await serve((req, res) => {
    res.writeHead(200, {'Content-Type': 'application/json', 'Content-Encoding': 'gzip'});
    res.end(zlib.gzipSync(JSON.stringify({ok: 'á'.repeat(50)})));
  });
  const t3 = createNativeTransport({origin: gz.origin});
  const rGz = JSON.parse(await t3(LIST_PATH, null, 6e6));
  assert.equal(rGz.s, 200);
  assert.ok(JSON.parse(rGz.t).ok.length === 50, 'gzip telo sa dekóduje');
  gz.close();
  console.log('Tipsport-native: výpadok siete a veľkosť tela sú prechodné zlyhania.');
}

// --- end-to-end cez zberač: v2 objavenie + detail cez ten istý AdaptiveRate ---
{
  const {hits, origin, close} = await serve((req, res) =>
    json(res, req.url.includes('/matches/') ? detail() : v2page()));
  let at = 1000, sleepTotal = 0;
  const saved = {}, markers = [];
  const d = {now: () => at, sleep: async ms => { at += ms / 1000; sleepTotal += ms / 1000; },
    plan: () => ({disabled: []}), off: () => false, load: () => saved, save: p => Object.assign(saved, p), cfg: {},
    bookConfig: {effective_ceiling_rps: 2, initial_rps: 1, workers: 1, technical_max_rps: 10},
    networkPaced: true,                     // zámerne konfliktné: natívny pace sa nesmie vypnúť
    nativeTransport: createNativeTransport({origin}),
    evalAsync: async () => { throw new Error('stránková cesta nesmie bežať'); },
    upload: async item => markers.push(item)};
  const col = new TipsportCollector(d);
  assert.equal(col.networkPaced, undefined, 'natívna vrstva nikdy neecho-uje networkPaced');
  assert.equal(col.state().telemetry.transport, 'native');
  const atBefore = at;
  await col.runDiscovery();
  const atAfterDiscovery = at;
  await col.runDetail('8424987');
  assert.equal(hits.length, 2, 'presne jedna v2 + jedna detail požiadavka');
  assert.equal(atAfterDiscovery - atBefore, 0, 'prvá požiadavka ide bez čakania (rozpočet zatiaľ nečerpaný)');
  assert.ok(at - atAfterDiscovery >= 0.99, 'druhá požiadavka čaká na ten istý AdaptiveRate interval 1/initial (Δ=' + (at - atAfterDiscovery) + ')');
  await col.runView('20', [20]);
  assert.equal(hits.length, 3, 'aj matchView (v3) ide natívnou cestou');
  const kinds = markers.map(m => JSON.parse(m.body).kind);
  assert.ok(kinds.includes('discovery') && kinds.includes('detail'), 'publikačné položky vznikli: ' + kinds);
  assert.ok(hits.every(h => h.method === 'POST' ? h.headers['content-type'] === 'application/json' : true));
  close();
  console.log('Tipsport-native: zberač beží end-to-end bez prehliadača, tempo drží jeden AdaptiveRate.');
}

// --- fail closed end-to-end: 429 raz a potom už žiadna ďalšia požiadavka ---
{
  const {hits, origin, close} = await serve((req, res) => json(res, {}, 429, {'Retry-After': '3600'}));
  let at = 2000;
  const saved = {}, markers = [];
  const d = {now: () => at, sleep: async ms => { at += ms / 1000; }, plan: () => ({disabled: []}),
    off: () => false, load: () => saved, save: p => Object.assign(saved, p), cfg: {},
    bookConfig: {effective_ceiling_rps: 10, initial_rps: .5, workers: 1},
    nativeTransport: createNativeTransport({origin}),
    upload: async item => markers.push(item)};
  const col = new TipsportCollector(d);
  const r = await col.runDiscovery();
  assert.equal(r.outcome, 'denied');
  await col.runDetail('8424987');
  assert.equal(hits.length, 1, 'po 429 žiadna ďalšia natívna požiadavka');
  assert.equal(saved.last_denial.status, 429);
  assert.equal(markers[0].data.status, 429);
  assert.ok(new TipsportCollector(d).blocked(), 'pamäť zákazu prežije reštart zberača');
  close();
  // 407 má rovnaký fail-closed efekt ako 429: dôkaz do brány, trvalá pamäť, žiadne opakovanie
  const x407 = await serve((req, res) => json(res, {}, 407));
  const savedB = {}, markersB = [];
  let atB = 5000;
  const dB = {now: () => atB, sleep: async ms => { atB += ms / 1000; }, plan: () => ({disabled: []}),
    off: () => false, load: () => savedB, save: pp => Object.assign(savedB, pp), cfg: {},
    bookConfig: {effective_ceiling_rps: 10, initial_rps: .5, workers: 1},
    nativeTransport: createNativeTransport({origin: x407.origin}),
    upload: async item => markersB.push(item)};
  const colB = new TipsportCollector(dB);
  assert.equal((await colB.runDiscovery()).outcome, 'denied');
  await colB.runDetail('8424987');
  assert.equal(x407.hits.length, 1, 'po 407 žiadna ďalšia požiadavka');
  assert.equal(savedB.last_denial.status, 407);
  assert.equal(markersB[0].data.status, 407, 'brána dostane presný status 407');
  x407.close();
  console.log('Tipsport-native: po odmietnutí 429 stojí celá pipeline, fail-closed pamäť prežíva reštart.');
}

// Rovnaký STOP nesmie z HTML údržby vyrobiť dôkaz výzvy v hlavičke ani zahodiť Retry-After.
for (const [status, responseHeaders, signal, mime] of [
  [403, {'cf-mitigated': 'challenge', 'cf-ray': '0123456789abcdef-PRG'}, 'cf_mitigated', 'text/html'],
  [200, {}, 'html_instead_of_json', 'text/html'],
  [401, {'cf-ray': 'untrusted arbitrary string'}, undefined, 'application/problem+json'],
]) {
  const {hits, origin, close} = await serve((_, res) => {
    res.writeHead(status, {...responseHeaders, 'Retry-After': '7200', 'Content-Type': mime + '; charset=utf-8'});
    res.end('<html>maintenance</html>');
  });
  try {
    const saved = {};
    const col = new TipsportCollector({now: () => 2000, sleep: async () => {}, cfg: {},
      plan: () => ({disabled: []}), off: () => false, load: () => saved, save: p => Object.assign(saved, p),
      bookConfig: {effective_ceiling_rps: 10, initial_rps: 1, workers: 1},
      nativeTransport: createNativeTransport({origin}), upload: async () => {}});
    assert.equal((await col.runDiscovery()).outcome, 'denied');
    await col.runDetail('8424987');
    assert.equal(hits.length, 1);
    assert.deepEqual([saved.last_denial.status, saved.last_denial.signal, saved.last_denial.http_status,
      saved.last_denial.retry_after_sec, col.blockedUntil],
    [signal ? 'challenge' : status, signal, status, 7200, 9200]);
    assert.equal(saved.last_denial.content_type, mime);
    assert.equal(saved.last_denial.cf_ray, status === 403 ? '0123456789abcdef-PRG' : undefined);
    assert.equal(saved.last_denial.request_started_at, 2000);
  } finally { close(); }
}

// --- redirect end-to-end: jediná požiadavka, žiadny follow-up hop, zápis dôkazu ---
{
  const {hits, origin, close} = await serve((req, res) => {
    res.writeHead(302, {'Location': 'http://offline.etipos.sk.example/'});
    res.end('<html>maintenance</html>');
  });
  let at = 3000;
  const saved = {}, markers = [];
  const d = {now: () => at, sleep: async ms => { at += ms / 1000; }, plan: () => ({disabled: []}),
    off: () => false, load: () => saved, save: p => Object.assign(saved, p), cfg: {},
    bookConfig: {effective_ceiling_rps: 10, initial_rps: .5, workers: 1},
    nativeTransport: createNativeTransport({origin}),
    upload: async item => markers.push(item)};
  const col = new TipsportCollector(d);
  const r = await col.runDiscovery();
  assert.equal(r.outcome, 'denied', 'presmerovanie = odmietnutie prístupu');
  assert.equal(hits.length, 1, 'bez follow-up hopu');
  assert.equal(saved.last_denial.status, 'redirect');
  close();
  console.log('Tipsport-native: presmerovanie je zamietnutie bez jediného follow-upu.');
}

console.log('test-tipsport-native.mjs: všetky testy prešli');
