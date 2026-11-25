// Testy zberača Tiposu bez siete a bez Chrome: atrapa stránky odpovedá na výrazy fetch.
import assert from 'node:assert/strict';
import {TiposCollector, TIPOS_ORIGIN, API, SPORTS, SITES, GAME_IDS, wcfDate, listBody, detailBody, isOurs, tokenOf, fetchExpression, eventCount, pageEvents} from './tipos.mjs';

const LIST = TIPOS_ORIGIN + API + 'GetWebStandardEvents', DETAIL = TIPOS_ORIGIN + API + 'GetWebStandardEventExt';
// odpoveď zoznamu: pole 1 (strom, tu prázdny) + pole 3 = počet zápasov
const listRv = n => Buffer.from([0x0a, 0x00, 0x18, ...(n < 128 ? [n] : [(n & 127) | 128, n >> 7])]).toString('base64');

function world(handler, extra = {}) {
  const w = {t: 1000, sent: [], calls: [], saved: [], busy: 0, maxBusy: 0, said: [], tok: {tok: 'abcdef0123456789abcdef0123456789', lang: 17},
    plan: {at: 1000, wanted: {tipos: []}, hot: {tipos: []}}};
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); }, plan: () => w.plan, token: () => w.tok, say: (...a) => w.said.push(a.join(' ')),
    cfg: {tipos_details: true, ...extra.cfg}, load: () => extra.state || {}, save: o => { w.saved.push(o); },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
      w.busy++; w.maxBusy = Math.max(w.maxBusy, w.busy);
      w.calls.push({ep: path.replace(API, ''), body, t: w.t});
      w.t += 0.1;                                   // požiadavka trvá 0,1 s
      const r = await handler(path.replace(API, ''), body, w);
      w.busy--;
      return JSON.stringify(typeof r === 'number' ? {s: r} : {s: 200, t: JSON.stringify(r)});
    }};
  return w;
}
const ok = (ep, body) => ({Result: 1, Token: body.Token, Type: 'x', ReturnValue: ep === 'GetWebStandardEvents' ? listRv({28: 91, 31: 64, 2: 93, 41: 39}[body.CategoryID] || 1) : Buffer.from('detail' + body.EventID).toString('base64')});

// pomocné funkcie
assert.deepEqual(Object.keys(SPORTS).map(Number).sort((a, b) => a - b), [2, 28, 31, 41]);
assert.equal(wcfDate(1794438000234.4), '/Date(1794438000234+0100)/');
const lb = listBody(28, 1000000, 32, false);
assert.deepEqual(lb, {CategoryID: '28', From: '/Date(1000000+0100)/', To: '/Date(116200000+0100)/', Top: 1000, Skip: 0, IncludeLiveCategories: false});
assert.deepEqual(detailBody('2960662'), {EventID: 2960662, UseLongPolling: false, TimeStamp: 0});
assert.equal(eventCount(listRv(91)), 91); assert.equal(eventCount(listRv(403)), 403); assert.equal(eventCount('%%'), 0); assert.equal(eventCount(Buffer.from([0x0f]).toString('base64')), -1);
// kľúč relácie sa číta len z vlastných požiadaviek stránky (50 zápasov, dlhé čakanie), nie z našich
assert.ok(isOurs(lb) && isOurs(detailBody(1)));
assert.ok(!isOurs({CategoryID: '28', Top: 50}) && !isOurs({EventID: 5, UseLongPolling: true, TimeStamp: 3}) && !isOurs({ActualEvents: true, UseLongPolling: true}));
assert.deepEqual(tokenOf(JSON.stringify({LanguageID: 17, Token: 'abcdef0123456789abcdef0123456789', CategoryID: '28', Top: 50})), {tok: 'abcdef0123456789abcdef0123456789', lang: 17});
assert.equal(tokenOf(JSON.stringify({LanguageID: 17, Token: 'abcdef0123456789abcdef0123456789', ...lb})), null);
assert.equal(tokenOf(JSON.stringify({Version: 3, LanguageID: 17})), null);            // úvodná požiadavka stránky kľúč ešte nemá
assert.equal(tokenOf(JSON.stringify({Token: 'x y'})), null); assert.equal(tokenOf('nie json'), null);
const fx = fetchExpression('GetWebStandardEvents', {a: 1});
assert.ok(fx.includes('tipkurz\\.etipos\\.sk') && fx.includes("method: 'POST'") && fx.includes('/WebServices/Api/SportsBettingService.svc/GetWebStandardEvents') && fx.includes('application/json'));

// poradie: najprv zoznamy všetkých športov, potom spárované zápasy; vždy len jedna požiadavka, najviac 5/s
let w = world(ok);
w.plan.wanted.tipos = ['201', '202', 'zle', '201'];
let c = new TiposCollector(w.d);
assert.equal(c.rate, 5); assert.equal(c.hours, 32); assert.equal(c.listSec, 10);
for (let i = 0; i < 6; i++) assert.equal(await c.step(), true);
assert.deepEqual(w.calls.slice(0, 4).map(x => x.body.CategoryID).sort(), ['2', '28', '31', '41']);
assert.deepEqual(w.calls.slice(4).map(x => [x.ep, x.body.EventID]), [['GetWebStandardEventExt', 201], ['GetWebStandardEventExt', 202]]);
assert.equal(await c.step(), false, 'nič splatné');
assert.equal(w.maxBusy, 1);
for (let i = 1; i < w.calls.length; i++) assert.ok(w.calls[i].t - w.calls[i - 1].t >= 0.2 - 1e-9, 'odstup začiatkov požiadaviek ≥ 0,2 s');
assert.ok(w.calls.every(x => x.body.Token === w.tok.tok && x.body.LanguageID === 17), 'každá požiadavka nesie kľúč stránky a jazyk');
assert.ok(w.calls.slice(0, 4).every(x => x.body.Top === 1000 && /^\/Date\(\d+\+0100\)\/$/.test(x.body.From) && x.body.IncludeLiveCategories === false));
assert.equal(c.events, 91 + 64 + 93 + 39);
// na server ide odpoveď tak, ako prišla, s krátkym popisom (šport / zápas) – kľúč relácie nikdy
const lists = w.sent.filter(x => x.url === LIST);
assert.equal(lists.length, 4); assert.equal(new Set(lists.map(x => x.body)).size, 4, 'každý šport má vlastné telo = vlastný súbor na serveri');
assert.ok(lists.every(x => x.captured_at > 0 && typeof x.data.ReturnValue === 'string' && Object.keys(x.data).length === 1));
assert.deepEqual(JSON.parse(lists.find(x => x.body.includes('28')).body), {CategoryID: '28'});
const dets = w.sent.filter(x => x.url === DETAIL);
assert.deepEqual(dets.map(x => JSON.parse(x.body)), [{EventID: 201}, {EventID: 202}]);
assert.ok(!JSON.stringify(w.sent).includes(w.tok.tok), 'kľúč relácie sa na server neposiela');

// horúce zápasy každých 6 s (len pri čerstvom pláne), majú prednosť pred ostatnými
w = world(ok, {cfg: {tipos_list_sec: 1000}}); c = new TiposCollector(w.d);
for (let i = 0; i < 4; i++) await c.step();
w.plan = {at: w.t, wanted: {tipos: ['500', '300']}, hot: {tipos: ['300']}};
await c.step(); assert.equal(w.calls.at(-1).body.EventID, 300);
await c.step(); assert.equal(w.calls.at(-1).body.EventID, 500);
assert.equal(await c.step(), false);
w.t += 7; w.plan.at = w.t;
await c.step(); assert.equal(w.calls.at(-1).body.EventID, 300, 'horúci po 6 s znova');
assert.equal(await c.step(), false, 'bežný spárovaný až po 20 s');
w.t += 70;                                                   // plán starší ako 60 s -> horúce sa neberú
await c.step(); assert.equal(w.calls.at(-1).body.EventID, 500);

// tempo a hranice z nastavenia; uložený nižší strop po bloku platí
c = new TiposCollector(world(ok, {cfg: {tipos_rps: 50, tipos_hours: 500, tipos_list_sec: 1, tipos_sports: [28, 999]}}).d);
assert.equal(c.rate, 10); assert.equal(c.hours, 168); assert.equal(c.listSec, 5); assert.deepEqual(c.sports, [28]);
c = new TiposCollector(world(ok, {state: {cap: 1.5}}).d); assert.equal(c.rate, 1.5);

// 429 -> 30 min stop, tempo 75 %, hlásenie na server, stav sa uloží; počas bloku žiadna požiadavka
w = world((ep, body) => body.CategoryID === '28' ? 429 : ok(ep, body), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
await c.step();
assert.ok(c.blocked()); assert.equal(c.rate, 3.75);
assert.deepEqual(w.saved.at(-1), {cap: 3.75, blockedUntil: c.blockedUntil});
assert.ok(w.sent.some(x => x.url === TIPOS_ORIGIN + '/__surebet_blocked' && x.data.status === 429));
const n429 = w.calls.length; w.t += 60;
assert.equal(await c.get('GetWebStandardEvents', listBody(28, w.t * 1000, 32)), null); assert.equal(w.calls.length, n429);
assert.ok(c.state().blocked_for > 1700 && c.state().site === 'tipos');

// API kľúč neprijme (Result 0): po troch odmietnutiach sa stránka načíta znova
w = world(() => ({Result: 0, ReturnValue: null}), {cfg: {tipos_sports: [28], tipos_list_sec: 10}}); c = new TiposCollector(w.d);
let why = await c.run(() => false);
assert.equal(why, 'page'); assert.equal(w.calls.length, 3); assert.equal(w.sent.filter(x => x.url === LIST).length, 0);
assert.equal(w.saved.at(-1).denied, 1);
// tretie odmietnutie po sebe (aj po dvoch nových načítaniach stránky) -> pri ďalšom štarte 30 min stáť
w = world(() => ({Result: 0}), {cfg: {tipos_sports: [28], tipos_list_sec: 10}, state: {denied: 2, deniedAt: 990}}); c = new TiposCollector(w.d);
assert.ok(!c.blocked()); await c.run(() => false); assert.equal(w.saved.at(-1).denied, 3);
w = world(ok, {state: {denied: 3, deniedAt: 995}}); c = new TiposCollector(w.d);
assert.ok(c.blocked() && c.blockedUntil - w.t === 1800); assert.equal(w.saved.at(-1).denied, 0); assert.ok(w.said.some(s => /odmieta/.test(s)));
// úspešná požiadavka po predošlom odmietnutí počítadlo vynuluje
w = world(ok, {cfg: {tipos_sports: [28]}, state: {denied: 2, deniedAt: 990}}); c = new TiposCollector(w.d);
await c.step(); assert.equal(w.saved.at(-1).denied, 0);
// staré odmietnutia (pred vyše 15 min) blok nespustia
c = new TiposCollector(world(ok, {state: {denied: 3, deniedAt: 10}}).d); assert.ok(!c.blocked());

// bez kľúča stránky sa nič neposiela; po 90 s čakania sa stránka načíta znova
w = world(ok); w.tok = null; c = new TiposCollector(w.d);
why = await c.run(() => false);
assert.equal(why, 'page'); assert.equal(w.calls.length, 0); assert.ok(w.t - 1000 > 90 && w.t - 1000 < 95);
assert.ok(w.sent.some(x => x.url === TIPOS_ORIGIN + '/__surebet_state' && /kľúč/.test(x.data.err)));

// stránka neodpovedá / zlá adresa -> nové načítanie; zatvorená karta -> koniec
w = world(() => { throw new Error('x'); }, {cfg: {tipos_sports: [28], tipos_list_sec: 10}}); c = new TiposCollector(w.d);
assert.equal(await c.run(() => false), 'page'); assert.equal(c.pageFail, 8);
c = new TiposCollector(world(ok).d); assert.equal(await c.run(() => true), 'stopped');

// dlhší beh: 4 športy, 5 horúcich, 150 spárovaných – tempo ≤ 5/s, zoznamy ~10 s, horúce ~6 s, prvých 60 ~20 s, ostatné ~60 s
w = world(ok); c = new TiposCollector(w.d);
const ids = Array.from({length: 150}, (_, i) => String(1000 + i));
const end = w.t + 20 * 60;
const upd = () => { w.plan = {at: w.t, wanted: {tipos: ids}, hot: {tipos: ids.slice(0, 5)}}; };
upd();
while (w.t < end) { upd(); if (!(await c.step())) w.t += 0.05; }
const gaps = (pick) => { const ts = w.calls.filter(pick).map(x => x.t); return ts.slice(1).map((t, i) => t - ts[i]).sort((a, b) => a - b); };
const med = a => a[Math.floor(a.length / 2)];
assert.ok(w.calls.length / (20 * 60) <= 5.0, 'tempo ≤ 5/s: ' + (w.calls.length / 1200).toFixed(2));
assert.equal(w.maxBusy, 1);
assert.ok(med(gaps(x => x.body.CategoryID === '28')) < 12, 'zoznam futbalu ~10 s: ' + med(gaps(x => x.body.CategoryID === '28')));
assert.ok(med(gaps(x => x.body.EventID === 1000)) < 8, 'horúci zápas ~6 s: ' + med(gaps(x => x.body.EventID === 1000)));
assert.ok(med(gaps(x => x.body.EventID === 1010)) < 27, 'prvých 60 spárovaných ~20 s: ' + med(gaps(x => x.body.EventID === 1010)));
assert.ok(med(gaps(x => x.body.EventID === 1100)) < 80, 'ostatné ~60 s: ' + med(gaps(x => x.body.EventID === 1100)));
assert.ok(new Set(w.calls.filter(x => x.body.EventID).map(x => x.body.EventID)).size === 150, 'dostane sa na všetky spárované zápasy');
console.log('  simulácia 20 min: tempo ' + (w.calls.length / 1200).toFixed(2) + '/s · zoznam ' + med(gaps(x => x.body.CategoryID === '28')).toFixed(1) + ' s · horúci ' + med(gaps(x => x.body.EventID === 1000)).toFixed(1) +
  ' s · prvých 60: ' + med(gaps(x => x.body.EventID === 1010)).toFixed(1) + ' s · ostatné: ' + med(gaps(x => x.body.EventID === 1100)).toFixed(1) + ' s');

// plné zoznamy (predvolené): v požiadavke sú čísla trhov, detaily sa nesťahujú; Synottip = tá istá trieda s inou stránkou
w = world(ok, {cfg: {tipos_details: false}}); w.plan = {at: w.t, wanted: {tipos: ['1', '2'], synottip: ['9']}, hot: {tipos: ['1']}};
c = new TiposCollector(w.d);
for (let i = 0; i < 12; i++) { w.plan.at = w.t; if (!(await c.step())) w.t += 1; }
assert.ok(w.calls.length >= 4 && w.calls.every(x => x.ep === 'GetWebStandardEvents'), 'len zoznamy');
assert.deepEqual(w.calls.find(x => x.body.CategoryID === '28').body.GameIds, GAME_IDS[28]);
assert.deepEqual(w.calls.find(x => x.body.CategoryID === '2').body.GameIds, [2, 6]);
assert.ok(w.sent.filter(x => /GetWebStandardEvents$/.test(x.url)).every(x => x.body === JSON.stringify({CategoryID: JSON.parse(x.body).CategoryID})), 'na server ide len číslo športu');
assert.equal(listBody(28, 0, 32, false).GameIds, undefined);
w = world(ok, {cfg: {synottip_rps: 2, synottip_sports: [28]}}); w.d.site = SITES.synottip; w.d.cfg = {synottip_rps: 2, synottip_sports: [28]};
c = new TiposCollector(w.d);
assert.equal(c.rate, 2); assert.equal(c.details, false); assert.deepEqual(c.sports, [28]);
await c.step();
assert.ok(w.sent.at(-1).url.startsWith('https://sport.synottip.sk/WebServices/'), 'Synottip odosiela pod svojou adresou');
assert.equal(c.state().site, 'synottip');
assert.ok(fetchExpression('X', {}, SITES.synottip.host).includes('sport\\.synottip\\.sk') && fetchExpression('X', {}).includes('tipkurz\\.etipos\\.sk'));

// ---- stránkovanie SynotTipu (SYNTETICKÉ odpovede: obal aj počty sú vymyslené, schéma je z app.min.js) ----
const vint = n => { const a = []; do { let b = n & 127; n = Math.floor(n / 128); if (n) b |= 128; a.push(b); } while (n); return Buffer.from(a); };
const pb = (f, p) => Buffer.isBuffer(p) ? Buffer.concat([vint(f * 8 + 2), vint(p.length), p]) : Buffer.concat([vint(f * 8), vint(p)]);
const pbEvent = i => Buffer.concat([pb(1, 900 + i), pb(2, Buffer.from('T' + i))]);
const listPage = (n, declared, {sportEvents = 0} = {}) => {          // n zápasov v súťaži, declared = UnpaginatedEventCount
  const leagues = Buffer.concat(Array.from({length: n}, (_, i) => pb(5, pbEvent(i))));
  const country = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('21')), pb(2, Buffer.from('Krajina')),
    ...Array.from({length: sportEvents}, (_, i) => pb(5, pbEvent(50 + i)))])), pb(2, pb(1, Buffer.concat([pb(1, Buffer.from('10')), pb(2, Buffer.from('Liga')), leagues])))]);
  const sport = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('28')), pb(2, Buffer.from('Futbal'))])), pb(4, country)]);
  return Buffer.concat([pb(1, pb(1, sport)), pb(3, declared)]).toString('base64');
};
assert.equal(pageEvents(listPage(0, 0)), 0);
assert.equal(pageEvents(listPage(2, 5)), 2);
assert.equal(pageEvents(listPage(1, 1, {sportEvents: 2})), 3, 'zápasy visia aj na úrovni športu/krajiny');
assert.equal(pageEvents('%%'), -1);
assert.equal(pageEvents(Buffer.from([0x0f]).toString('base64')), -1);
// stránkovaný zoznam pozná isOurs (GameIds / Skip > 0, nie Top), kľúč sa z neho nečíta
const pagedBody = listBody(28, 1000000, 32, true, 500, 500);
assert.ok(isOurs(pagedBody) && pagedBody.Top === 500 && pagedBody.Skip === 500);
assert.ok(isOurs({CategoryID: '28', Top: 500, Skip: 0, GameIds: [19]}), 'plný zoznam = naša požiadavka');
assert.ok(isOurs({CategoryID: '28', Top: 500, Skip: 500}), 'ďalšia stránka = naša požiadavka');
assert.equal(tokenOf(JSON.stringify({LanguageID: 17, Token: 'abcdef0123456789abcdef0123456789', ...pagedBody})), null);
assert.ok(!isOurs({CategoryID: '28', Top: 50, Skip: 0}), 'požiadavka stránky (50 zápasov, bez GameIds) nie je naša');
assert.deepEqual(tokenOf(JSON.stringify({LanguageID: 17, Token: 'abcdef0123456789abcdef0123456789', CategoryID: '28',
  From: '/Date(1+0100)/', To: '/Date(2+0100)/', Top: 50, Skip: 0})), {tok: 'abcdef0123456789abcdef0123456789', lang: 17},
  'kľúč sa číta z požiadavky stránky aj keď nesie From/To');

// dávka: plná stránka (2 = Top) pokračuje, kratšia (1) ju ukončí; na server ide každá stránka s Skip/Top/page/pass
w = world((ep, body) => ({Result: 1, Token: body.Token, ReturnValue: body.Skip === 0 ? listPage(2, 5) : listPage(1, 5)}),
  {cfg: {synottip_rps: 5, synottip_sports: [28], synottip_page_size: 2, synottip_max_pages: 3, synottip_list_sec: 1000}});
w.d.site = SITES.synottip;
c = new TiposCollector(w.d);
assert.equal(c.paged, true); assert.equal(c.pageSize, 2); assert.equal(c.maxPages, 3); assert.equal(c.details, false);
assert.equal(await c.step(), true);
assert.deepEqual(w.calls.map(x => [x.body.Skip, x.body.Top, x.body.CategoryID]), [[0, 2, '28'], [2, 2, '28']], 'Skip sa posúva o počet zápasov stránky');
assert.ok(w.calls.every(x => x.body.GameIds && x.body.GameIds.length), 'plné zoznamy (GameIds) aj pri stránkovaní');
const ups = w.sent.filter(x => /GetWebStandardEvents$/.test(x.url)).map(x => JSON.parse(x.body));
assert.deepEqual(ups.map(x => [x.CategoryID, x.Skip, x.Top, x.page]), [['28', 0, 2, 0], ['28', 2, 2, 1]]);
assert.equal(ups[0].pass, ups[1].pass, 'jedna dávka = jedno pass');
assert.ok(Number.isInteger(ups[0].pass) && ups[0].pass > 0);
assert.equal(c.events, 5, 'počet zápasov športu = UnpaginatedEventCount');
assert.equal(await c.step(), false, 'ďalšia dávka až po listSec');

// plné stránky až do stropu: najviac maxPages požiadaviek, žiadna „posledná" stránka -> zberač to hlási
w = world((ep, body) => ({Result: 1, Token: body.Token, ReturnValue: listPage(2, 99)}),
  {cfg: {synottip_sports: [28], synottip_page_size: 2, synottip_max_pages: 3, synottip_list_sec: 1000}});
w.d.site = SITES.synottip;
c = new TiposCollector(w.d);
await c.step();
assert.equal(w.calls.length, 3, 'najviac maxPages požiadaviek na dávku');
assert.deepEqual(w.calls.map(x => x.body.Skip), [0, 2, 4]);
assert.equal(w.sent.filter(x => /GetWebStandardEvents$/.test(x.url)).length, 3, 'každá stránka ide na server (brána nič neodstráni)');
assert.match(c.stat.err, /nedokončený/);

// Tipos zostáva na jednej požiadavke: Top 1000, Skip 0, telo na server len CategoryID
w = world(ok, {cfg: {tipos_sports: [28], tipos_list_sec: 1000}});
c = new TiposCollector(w.d);
assert.equal(c.paged, false); assert.equal(c.pageSize, 1000); assert.equal(c.maxPages, 1);
await c.step();
assert.deepEqual(w.calls.map(x => [x.body.Skip, x.body.Top]), [[0, 1000]]);
assert.deepEqual(JSON.parse(w.sent.at(-1).body), {CategoryID: '28'});
assert.equal(listBody(28, 0, 32, false, 500, 400).Skip, 500);

console.log('tipos: všetky testy prešli ✅');
