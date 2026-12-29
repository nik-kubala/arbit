// Testy zberača Tiposu bez siete a bez Chrome: atrapa stránky odpovedá na výrazy fetch.
import assert from 'node:assert/strict';
import {TiposCollector, TIPOS_ORIGIN, API, INIT_API, initBody, SPORTS, SITE_SPORTS, SITES, GAME_IDS, MAX_GAME_ID, CATALOGUE_SEC, wcfDate, listBody, detailBody, catalogueBody, isOurs, tokenOf, fetchExpression, eventCount, pageEvents, pageGames, availableGames, catalogueSports, detailContents} from './tipos.mjs';

const LIST = TIPOS_ORIGIN + API + 'GetWebStandardEvents', DETAIL = TIPOS_ORIGIN + API + 'GetWebStandardEventExt';
// odpoveď zoznamu: pole 1 (strom, tu prázdny) + pole 3 = počet zápasov
const listRv = n => Buffer.from([0x0a, 0x00, 0x18, ...(n < 128 ? [n] : [(n & 127) | 128, n >> 7])]).toString('base64');

function world(handler, extra = {}) {
  // `state` = obsah súboru stavu; `save` je merge (ako production `collectorState` v main.mjs:
  // `{...state, ...patch}`), takže ďalší zberač vidí presne to, čo by videl po reštarte.
  // Bootstrap: server vydá anonymný kľúč cez GetLiveInitData (tie požiadavky sedia v w.boots); API volania
  // (w.calls) ho nesú. Staré počty tým zostávajú čisté – bootstrap je len obstaranie relácie.
  const w = {t: 1000, sent: [], calls: [], boots: [], saved: [], busy: 0, maxBusy: 0, said: [], issued: {tok: 'abcdef0123456789abcdef0123456789', lang: 17},
    state: {catAt: 1000, ...(extra.state || {})}, plan: {at: 1000, wanted: {tipos: []}, hot: {tipos: []},
      generation: {synottip: 0}, capture_epoch: {synottip: '0123456789ab'}}};   // catAt: katalóg Synottipu je čerstvý
  w.d = {now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); }, plan: () => w.plan, say: (...a) => w.said.push(a.join(' ')),
    cfg: {tipos_details: true, ...extra.cfg}, load: () => w.state, save: o => { w.saved.push(o); w.state = {...w.state, ...o}; },
    evalAsync: async expr => {
      const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
      w.busy++; w.maxBusy = Math.max(w.maxBusy, w.busy);
      const ep = path.startsWith(API) ? path.slice(API.length) : path;   // INIT_API je plná cesta mimo API prefix
      (ep === INIT_API ? w.boots : w.calls).push({ep, body, t: w.t});
      w.t += 0.1;                                   // požiadavka trvá 0,1 s
      let r = await handler(ep, body, w);
      if (ep === INIT_API && r && typeof r === 'object' && r.Result === 1 && r.Token === undefined) r = {...r, Token: w.issued.tok};
      w.busy--;
      if (typeof r === 'number') return JSON.stringify({s: r});          // celá obálka: HTTP stav
      if (r && r.s !== undefined) return JSON.stringify(r);              // obálka s Retry-After (alebo HTML)
      return JSON.stringify({s: 200, t: JSON.stringify(r)});             // API odpoveď {Result, ReturnValue}
    }};
  return w;
}
const ok = (ep, body) => ep === INIT_API
  ? {Result: 1, Type: 'x', ReturnValue: ''}
  : {Result: 1, Token: body.Token, Type: 'x', ReturnValue: ep === 'GetWebStandardEvents' ? listRv({28: 91, 31: 64, 2: 93, 41: 39}[body.CategoryID] || 1) : Buffer.from('detail' + body.EventID).toString('base64')};
// Pomocník scenárov zlyhaní: bootstrap relácie prejde normálne (session endpoint je zdravý),
// zlyhanie cieli na API požiadavky. Neúspech samotného vydania kľúča pokrývajú scenáre vyššie.
const apiOnly = fn => (ep, body) => ep === INIT_API ? ok(ep, body) : fn(ep, body);

// pomocné funkcie: rozsah športov a typov trhov podľa dôkazov (archív nike-synottip-scraper: SPORTS/platformMarkets,
// mapping RULES); Tipos zostáva na pôvodných 4 športoch
assert.deepEqual(Object.keys(SPORTS).map(Number).sort((a, b) => a - b), [2, 5, 28, 31, 41, 43, 54, 97]);
assert.deepEqual(SITE_SPORTS.tipos, [28, 31, 2, 41]);
assert.deepEqual(SITE_SPORTS.synottip, [28, 31, 2, 41, 5, 54, 43, 97]);
for (const id of SITE_SPORTS.synottip) {
  assert.ok(SPORTS[id], 'šport ' + id + ' má meno');
  assert.ok(GAME_IDS[id].length && GAME_IDS[id].every(g => Number.isInteger(g) && g > 0 && g <= MAX_GAME_ID),
    'typy trhov športu ' + id + ' sú v platnom rozsahu (syntetické „Zápasy“ sa nežiadajú)');
}
assert.deepEqual(GAME_IDS[5], [2, 13, 19, 24, 25, 182], 'basketbal: archív (2/24/25) + mapping RULES (19/13/182)');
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
assert.ok(fx.includes('CF-Mitigated') && fx.includes('Retry-After'), 'overenie si drží Retry-After hlavičky (pauza sa neskráti)');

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
assert.ok(w.calls.every(x => x.body.Token === w.issued.tok && x.body.LanguageID === 17), 'každá API požiadavka nesie vydaný kľúč a jazyk');
assert.ok(w.boots.length === 1 && w.boots[0].ep === INIT_API && w.boots[0].body.Version === 'SK-I', 'relácia sa bootstrapuje raz cez GetLiveInitData');
assert.ok(w.calls.slice(0, 4).every(x => x.body.Top === 1000 && /^\/Date\(\d+\+0100\)\/$/.test(x.body.From) && x.body.IncludeLiveCategories === false));
assert.equal(c.events, 91 + 64 + 93 + 39);
// na server ide odpoveď tak, ako prišla, s krátkym popisom (šport / zápas) – kľúč relácie nikdy
const lists = w.sent.filter(x => x.url === LIST);
assert.equal(lists.length, 4); assert.equal(new Set(lists.map(x => x.body)).size, 4, 'každý šport má vlastné telo = vlastný súbor na serveri');
assert.ok(lists.every(x => x.captured_at > 0 && typeof x.data.ReturnValue === 'string' && Object.keys(x.data).length === 1));
assert.deepEqual(JSON.parse(lists.find(x => x.body.includes('28')).body), {CategoryID: '28'});
const dets = w.sent.filter(x => x.url === DETAIL);
assert.deepEqual(dets.map(x => JSON.parse(x.body)), [{EventID: 201}, {EventID: 202}]);
assert.ok(!JSON.stringify(w.sent).includes(w.issued.tok), 'kľúč relácie sa na server neposiela');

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
assert.equal(w.saved.at(-1).cap, 3.75); assert.equal(w.saved.at(-1).blockedUntil, c.blockedUntil);
assert.equal(w.saved.at(-1).adaptive_rate.current, 3.75, 'tempo sa učí aj v adaptive_rate (prežije reštart)');
assert.ok(w.sent.some(x => x.url === TIPOS_ORIGIN + '/__surebet_blocked' && x.data.status === 429));
assert.equal(c.state().err, 'HTTP 429', 'diagnostika je len stav, nie telo či kľúč');
assert.equal(new TiposCollector(world(ok, {state: w.state}).d).rate, 3.75, 'po reštarte platí naučené tempo');
const n429 = w.calls.length; w.t += 60;
assert.equal(await c.get('GetWebStandardEvents', listBody(28, w.t * 1000, 32)), null); assert.equal(w.calls.length, n429);
assert.ok(c.state().blocked_for > 1700 && c.state().site === 'tipos');

// API kľúč neprijme (Result 0, bez dokumentovaného expiračného kontraktu): nepriehľadné odmietnutie
// prístupu – terminálny STOP cez 'denied' hlásenie, žiadna obnova relácie ani ďalšia poverenka.
w = world((ep, body) => ep === INIT_API ? ok(ep, body) : ({Result: 0, ReturnValue: null}), {cfg: {tipos_sports: [28], tipos_list_sec: 10}}); c = new TiposCollector(w.d);
await c.step();
assert.ok(c.blocked()); assert.equal(w.calls.length, 1); assert.equal(w.boots.length, 1);
assert.equal(w.sent.filter(x => x.url === LIST).length, 0);
assert.equal(w.sent.find(x => x.url === TIPOS_ORIGIN + '/__surebet_blocked').data.status, 'denied');
assert.equal(c.session, null, 'odmietnutý kľúč sa zahodí');
assert.equal(await c.step(), false, 'po zákaze nič nebeží');
// uložené odmietnutia z minulosti (denied v stave) zostávajú len historickou evidenciou – štart zberača
// ich zohľadní cez bránu/persistované zákazy operátora, nie domnienkou o zdroji
c = new TiposCollector(world(ok, {state: {denied: 3, deniedAt: 10}}).d); assert.ok(!c.blocked());

// Server kľúč nevydá (200 bez platného tokenu = výzva/odmietnutie účtu): STOP cez terminálnu cestu
// prístupového odmietnutia – žiadne opätovné vydanie tokenu, žiadny cooldown retry, žiadna API požiadavka.
w = world((ep, body) => ep === INIT_API ? {Result: 1, Token: '', ReturnValue: ''} : ok(ep, body), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
await c.step();
assert.ok(c.blocked(), 'nevydaný kľúč = terminálne odmietnutie');
assert.equal(w.calls.length, 0, 'bez kľúča sa nič neposiela'); assert.equal(w.boots.length, 1, 'kľúč sa nevydáva znova');
assert.equal(w.sent.find(x => x.url === TIPOS_ORIGIN + '/__surebet_blocked').data.status, 'denied', 'hlásenie bráne = trvalý zákaz do obnovy operátorom');
assert.equal(c.state().err, 'HTTP denied');
// 401/redirect na bootstrap endpointe = prístupové odmietnutie (terminálne), žiadne re-bootstrap opakovanie
w = world(() => 401, {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
await c.step();
assert.ok(c.blocked() && c.state().last_status === 401); assert.equal(w.boots.length, 1, '401 na bootstrape sa neopakuje');
assert.equal(w.calls.length, 0);
w = world(() => ({s: 'redirect'}), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
await c.step();
assert.ok(c.blocked(), 'presmerovanie API (údržba/prihlásenie) je odmietnutie trasy, nie ponuka');
assert.equal(c.state().err, 'HTTP redirect');
assert.equal(w.sent.find(x => x.url === TIPOS_ORIGIN + '/__surebet_blocked').data.status, 'redirect');
assert.equal(w.calls.length, 0);

// stránka neodpovedá / zlá adresa -> nové načítanie; zatvorená karta -> koniec
w = world(() => { throw new Error('x'); }, {cfg: {tipos_sports: [28], tipos_list_sec: 10}}); c = new TiposCollector(w.d);
assert.equal(await c.run(() => false), 'page'); assert.equal(c.pageFail, 8);
// požiadavka, ktorú CDP vôbec neodoslal (karta zanikla), sa ako HTTP výsledok zdroja nepočíta
w = world(() => { throw Object.assign(new Error('x'), {code: 'CDP_NOT_SENT'}); }, {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
assert.equal(await c.step(), true);
assert.equal(c.pageFail, 1); assert.equal(c.state().adaptive_rate.sample_count, 0, 'neodoslaná požiadavka nie je chyba zdroja');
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
assert.equal(c.rate, 1, 'fail-closed strop 1/s drží aj explicitné synottip_rps 2'); assert.equal(c.details, false); assert.deepEqual(c.sports, [28]);
await c.step();
assert.ok(w.sent.at(-1).url.startsWith('https://sport.synottip.sk/WebServices/'), 'Synottip odosiela pod svojou adresou');
assert.equal(c.state().site, 'synottip');
assert.ok(fetchExpression('X', {}, SITES.synottip.host).includes('sport\\.synottip\\.sk') && fetchExpression('X', {}).includes('tipkurz\\.etipos\\.sk'));

for (const result of [0, 3, 2, 99]) {
  const mock = world((ep, body, w) => ep === INIT_API
    ? {...ok(ep, body), Token: `token-${w.boots.length}`}
    : result === 0 && w.calls.length === 2 ? ok(ep, body) : {Result: result, Token: 'secret'});
  mock.d.site = SITES.synottip;
  const collector = new TiposCollector(mock.d);
  const rv = await collector.get('GetWebStandardEvents', {CategoryID: 28});
  assert.equal(rv, result === 0 ? listRv(91) : null);
  assert.deepEqual(mock.calls.map(x => x.body.Token), result === 0 || result === 3 ? ['token-1', 'token-2'] : ['token-1']);
  const requests = [...mock.boots, ...mock.calls].sort((a, b) => a.t - b.t);
  assert.ok(requests.slice(1).every((x, i) => x.t - requests[i].t >= 0.999));
  assert.equal(collector.blocked(), result === 3 || result === 99);
  assert.equal(mock.sent.some(x => JSON.stringify(x).includes('secret')), false);
  if (result === 3 || result === 99) assert.ok(mock.said.some(s => s.includes(`Result=${result}`)));
}

// ---- stránkovanie SynotTipu (SYNTETICKÉ odpovede: obal aj počty sú vymyslené, schéma je z app.min.js) ----
const vint = n => { const a = []; do { let b = n & 127; n = Math.floor(n / 128); if (n) b |= 128; a.push(b); } while (n); return Buffer.from(a); };
const pb = (f, p) => Buffer.isBuffer(p) ? Buffer.concat([vint(f * 8 + 2), vint(p.length), p]) : Buffer.concat([vint(f * 8), vint(p)]);
const pbEvent = (i, date) => Buffer.concat([pb(1, 900 + i), pb(2, Buffer.from('T' + i)),
  ...(date === undefined ? [] : [pb(4, pb(1, date))])]);
const listPage = (n, declared, {sportEvents = 0, ids, date, category = '28'} = {}) => {
  const leagues = Buffer.concat((ids || Array.from({length: n}, (_, i) => i)).map(i => pb(5, pbEvent(i, date))));
  const country = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('21')), pb(2, Buffer.from('Krajina')),
    ...Array.from({length: sportEvents}, (_, i) => pb(5, pbEvent(50 + i)))])), pb(2, pb(1, Buffer.concat([pb(1, Buffer.from('10')), pb(2, Buffer.from('Liga')), leagues])))]);
  const sport = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from(category)), pb(2, Buffer.from('Futbal'))])), pb(4, country)]);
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

// A slow gateway must not evict prior pages or turn a paused pass into a new one.
for (const stop of [false, true, 'blocked', 'paused']) {
  const page = world((ep, b) => ({Result: 1, ReturnValue: listPage(b.Skip ? 1 : 2, 3)}),
    {cfg: {synottip_sports: [28], synottip_page_size: 2}});
  const q = {up: {queue: [], bytes: 0}, budget: {keep: 120, bytes: 32 * 1024 * 1024}};
  let extPaused = false;
  page.d.site = SITES.synottip;
  page.d.uploadQueue = q;
  page.d.paused = () => extPaused;
  page.d.upload = async item => { page.sent.push(item); q.up.bytes = 18 * 1024 * 1024; };
  const collector = new TiposCollector(page.d);
  const pause = page.d.sleep;
  let waits = 0;
  page.d.sleep = async ms => {
    await pause(ms);
    if (!q.up.bytes) return;
    assert.equal(page.calls.length, 1);
    waits++;
    if (stop === true) collector.stop();
    else if (stop === 'blocked') { collector.blockedUntil = page.t + 60; q.up.bytes = 0; }
    else if (stop === 'paused') { extPaused = true; q.up.bytes = 0; }
    else q.up.bytes = 0;
  };
  await collector.step();
  assert.equal(waits, 1);
  assert.deepEqual(page.calls.map(c => c.body.Skip), stop ? [0] : [0, 2]);
  assert.equal(page.sent.length, page.calls.length);
  assert.equal(new Set(page.sent.map(item => JSON.parse(item.body).pass)).size, 1);
}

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

// ---- Synottip: From/To, AvailableGames, adaptívne tempo a terminálne stavy ----
// natívna požiadavka Synotipu From/To nemá (archív synottip.js:30); Tipos si ho necháva
assert.equal(listBody(28, 0, 32, false, 0, 500, false).From, undefined);
assert.equal(listBody(28, 0, 32, false, 0, 500, true).To, '/Date(115200000+0100)/');
assert.deepEqual(listBody(28, 0, 32, true, 0, 500, false, [19, 25]).GameIds, [19, 25]);

// AvailableGames = pole 2 (GameFilterItem{Id}); syntetické uint64 „Zápasy“ 18446744073709551517 sa vynechá (HTTP 400)
const pbBig = (f, n) => { const a = []; let v = BigInt(n); do { let b = Number(v & 127n); v >>= 7n; if (v) b |= 128; a.push(b); } while (v); return Buffer.from([f * 8, ...a]); };
const gamesPage = ids => Buffer.concat([Buffer.from(listPage(1, 1), 'base64'),
  ...ids.map(i => pb(2, Buffer.concat([pb(1, i), pb(2, Buffer.from('T'))]))),
  pb(2, pbBig(1, 18446744073709551517n))]).toString('base64');
assert.deepEqual(availableGames(gamesPage([25, 19, 0])), [19, 25]);
assert.deepEqual(availableGames('%%'), []);

// predvolené športy podľa stránky; nastavenie filtruje len na pre stránku doložené športy
w = world(ok, {cfg: {synottip_list_sec: 1000}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
assert.deepEqual(c.sports, SITE_SPORTS.synottip);
w = world(ok, {cfg: {synottip_sports: [28, 999, 42]}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
assert.deepEqual(c.sports, [28], 'neznámy alebo pre Synottip nedoložený šport sa nezbiera');

// stránkovaný zoznam Synotipu: bez From/To, s doloženými GameIds; brána vidí, o ktoré typy sme žiadali
w = world(ok, {cfg: {synottip_sports: [28], synottip_list_sec: 1000, synottip_page_size: 2}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
await c.step();
assert.equal(w.calls[0].body.From, undefined); assert.equal(w.calls[0].body.To, undefined);
assert.deepEqual(w.calls[0].body.GameIds, GAME_IDS[28]);
const upS = JSON.parse(w.sent.find(x => /GetWebStandardEvents$/.test(x.url)).body);
assert.deepEqual([upS.CategoryID, upS.Skip, upS.Top, upS.page], ['28', 0, 2, 0]);
assert.deepEqual(upS.GameIds, GAME_IDS[28]);
assert.ok(!JSON.stringify(w.sent).includes(w.issued.tok) && !JSON.stringify(w.saved).includes(w.issued.tok), 'kľúč sa neukladá ani neloguje');

// AvailableGames: Synottip ďalšou dávkou žiada GAME_IDS ∪ AvailableGames (bez syntetického uint64); dávka, ktorá už beží,
// typy nemení (všetky jej stránky majú tie isté GameIds)
let adv = [19, 25, 2629];
w = world((ep, body) => ({Result: 1, ReturnValue: ep === 'GetWebStandardEvents' ? gamesPage(adv) : Buffer.from('x').toString('base64')}),
  {cfg: {synottip_sports: [28], synottip_list_sec: 5}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
assert.equal(c.pageSize, 100); assert.equal(c.maxPages, 20);
await c.step();
assert.equal(c.available.get(28), 3);
assert.deepEqual(c.state().available, {'28': 3});
assert.deepEqual(w.calls.at(-1).body.GameIds, GAME_IDS[28], 'prvá dávka: ponuka ešte nie je známa');
assert.ok(w.said.some(s => /ďalšia dávka žiada 11/.test(s)), 'zmena typov sa ohlási');
w.t += 10; await c.step();
assert.deepEqual(w.calls.at(-1).body.GameIds, [...GAME_IDS[28], 2629].sort((a, b) => a - b), 'ponúkaný typ sa žiada');
assert.deepEqual(JSON.parse(w.sent.filter(x => /GetWebStandardEvents$/.test(x.url)).at(-1).body).GameIds, w.calls.at(-1).body.GameIds,
  'brána vidí presne žiadané typy');
adv = [19, 25]; w.t += 10; await c.step(); w.t += 10; await c.step();
assert.deepEqual(w.calls.at(-1).body.GameIds, GAME_IDS[28], 'stiahnutý typ sa prestane žiadať, doložené ostávajú');
// Tipos žiada len doložené typy a nový typ raz ohlási
w = world((ep, body) => ({Result: 1, ReturnValue: ep === 'GetWebStandardEvents' ? gamesPage([19, 25, 2629]) : Buffer.from('x').toString('base64')}),
  {cfg: {tipos_sports: [28], tipos_list_sec: 5}}); c = new TiposCollector(w.d);
await c.step(); w.t += 10; await c.step();
assert.deepEqual(w.calls.at(-1).body.GameIds, GAME_IDS[28]);
assert.equal(w.said.filter(s => /2629/.test(s)).length, 1);

// Katalóg športov Synottipu (GetWebStandardCategories; schéma app.min.js: pole 1 -> pole 1* {Base{Id, Name}, podkategórie pole 4*}).
// Šport = prvá úroveň s podkategóriami; skratky („NHL“) podkategórie nemajú a ich zápasy sú v športe.
const cat = (id, children) => pb(1, Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from(String(id))), pb(2, Buffer.from('S' + id))])),
  ...Array.from({length: children}, (_, i) => pb(4, pb(1, pb(1, Buffer.from('x' + id + i)))))]));
const cats = (...list) => pb(1, Buffer.concat(list.map(([id, n]) => cat(id, n)))).toString('base64');
assert.deepEqual(catalogueSports(cats([160, 0], [28, 3], [32, 1], [97, 2])), [28, 32, 97]);
assert.deepEqual(catalogueSports('%%'), []);
// vlastný katalóg nie je natívna požiadavka (stránka posiela IncludeLiveCategories: true) – kľúč sa z neho nečíta
assert.ok(isOurs(catalogueBody()) && !isOurs({LanguageID: 17, TimeStamp: 230618727, IncludeLiveCategories: true}));
assert.equal(tokenOf(JSON.stringify({LanguageID: 17, Token: 'abcdef0123456789abcdef0123456789', ...catalogueBody()})), null);
assert.ok(isOurs({CategoryID: '32', Top: 200, Skip: 0, IncludeLiveCategories: false}), 'zoznam nového športu bez GameIds je náš (Top > 50)');
// zápas s trhmi: Event pole 6 GameGroups -> pole 3 Games -> pole 1 ID („57d123“ = typ 57)
const evGames = (i, types) => Buffer.concat([pb(1, 900 + i), pb(2, Buffer.from('T' + i)),
  pb(6, Buffer.concat(types.map(t => pb(3, pb(1, Buffer.from(t + 'd' + i))))))]);
const typedPage = (types, adv) => {
  const league = pb(1, Buffer.concat([pb(1, Buffer.from('10')), pb(2, Buffer.from('Liga')), pb(5, evGames(1, types))]));
  const sport = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('32')), pb(2, Buffer.from('Baseball'))])), pb(4, Buffer.concat([pb(1, pb(1, Buffer.from('21'))), pb(2, league)]))]);
  return Buffer.concat([pb(1, pb(1, sport)), pb(3, 1), ...adv.map(g => pb(2, pb(1, g)))]).toString('base64');
};
assert.deepEqual(pageGames(typedPage([57, 3, 57], [])), [3, 57]);
// katalóg -> nový šport (baseball 32 nemá GAME_IDS): prvá dávka bez GameIds (server vráti hlavný trh), z nej sa naučí
// hlavný typ 57, ďalšia dávka žiada hlavný typ ∪ AvailableGames; katalóg sa opakuje po CATALOGUE_SEC
let catalogue = cats([160, 0], [28, 2], [32, 1]);
w = world((ep, body) => ({Result: 1, ReturnValue: ep === 'GetWebStandardCategories' ? catalogue
  : body.CategoryID === '32' ? typedPage(body.GameIds ? [57, 3] : [57], [3, 4]) : listPage(1, 1)}),
  {cfg: {synottip_list_sec: 5}, state: {catAt: 0}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
assert.deepEqual(c.sports, SITE_SPORTS.synottip, 'pred katalógom doložené športy');
await c.step();
assert.deepEqual(w.calls[0], {ep: 'GetWebStandardCategories', body: {LanguageID: 17, Token: w.issued.tok, ...catalogueBody()}, t: w.calls[0].t});
assert.deepEqual(c.sports, [28, 32]); assert.deepEqual(w.state.catalogue, [28, 32]);
assert.ok(w.said.some(s => /katalóg ponúka 2 športov, pridané 32, stiahnuté 31, 2, 41, 5, 54, 43, 97/.test(s)), w.said.join('\n'));
await c.step(); await c.step();
const first32 = w.calls.find(x => x.body.CategoryID === '32');
assert.equal(first32.body.GameIds, undefined, 'neznámy šport: prvá dávka bez GameIds');
assert.equal(JSON.parse(w.sent.find(x => /GetWebStandardEvents$/.test(x.url) && JSON.parse(x.body).CategoryID === '32').body).GameIds, undefined,
  'brána nedostane prázdne GameIds (zamietla by ich)');
assert.deepEqual(c.games.get(32), [3, 4, 57]);
w.t += 10; await c.step(); await c.step();
assert.deepEqual(w.calls.filter(x => x.body.CategoryID === '32').at(-1).body.GameIds, [3, 4, 57], 'hlavný typ ∪ AvailableGames');
// nové načítanie stránky (nový zberač): katalóg, typy aj hlavné typy zo stavu, bez nového katalógu
const again = new TiposCollector(w.d);
assert.deepEqual(again.sports, [28, 32]); assert.deepEqual(again.games.get(32), [3, 4, 57]); assert.deepEqual([...again.mains.get(32)], [57]);
assert.notEqual(again.next()[0], 'cats');
// katalóg sa opakuje; nečitateľný alebo odmietnutý katalóg športy nemení
w.t += CATALOGUE_SEC; catalogue = 'eA=='; await c.step();
assert.equal(w.calls.at(-1).ep, 'GetWebStandardCategories'); assert.deepEqual(c.sports, [28, 32]); assert.match(c.stat.err, /katalóg/);
// `synottip_sports` zúži aj katalóg
w = world((ep, body) => ({Result: 1, ReturnValue: ep === 'GetWebStandardCategories' ? cats([28, 1], [32, 1]) : listPage(1, 1)}),
  {cfg: {synottip_sports: [32]}, state: {catAt: 0}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
assert.deepEqual(c.sports, []); await c.step(); assert.deepEqual(c.sports, [32]);

// stav pre panel: adaptívne tempo a práca; kľúč relácie v ňom nikdy nie je
const stS = c.state();
assert.equal(stS.rps, 1); assert.equal(stS.adaptive_rate.current_rps, 1); assert.equal(stS.adaptive_rate.hard_max_rps, 1);
assert.ok(!JSON.stringify(stS).includes(w.issued.tok));
// Synottip má fail-closed strop 1/s: explicitný synottip_hard_max_rps ho nedvihne, len zníži
w = world(ok, {cfg: {synottip_rps: 1, synottip_hard_max_rps: 8}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
assert.equal(c.rate, 1); assert.equal(c.state().adaptive_rate.hard_max_rps, 1, 'fail-closed strop sa konfiguráciou nedvihne'); assert.equal(c.state().adaptive_rate.initial_rps, 1);
w = world(ok, {cfg: {synottip_hard_max_rps: 0.5}}); w.d.site = SITES.synottip; c = new TiposCollector(w.d);
assert.equal(c.state().adaptive_rate.hard_max_rps, 0.5, 'strop sa konfiguráciou môže znížiť');
// hardLimit sa odvodzuje z overenej centrály (max 10), nie z operátorského stropu: bez centrály fail-closed 1,
// s centrálou 10 sa adaptívny strop smie naučiť vyššie, operátorský strop ho môže len znížiť
w = world(ok, {cfg: {synottip_rps: 1, synottip_hard_max_rps: 8}}); w.d.site = SITES.synottip;
assert.equal(new TiposCollector(w.d).state().adaptive_rate.hard_max_rps, 1, 'bez centrály zostáva bezpečný strop 1/s');
w.d.cfg = {synottip_rps: 1, bookmakers_central: {effective_ceiling_rps: 10, enabled: true}};
assert.equal(new TiposCollector(w.d).state().adaptive_rate.hard_max_rps, 10, 'overená centrála povolí učenie až po 10/s');
w.d.cfg = {synottip_rps: 1, synottip_hard_max_rps: 2, bookmakers_central: {effective_ceiling_rps: 10, enabled: true}};
assert.equal(new TiposCollector(w.d).state().adaptive_rate.hard_max_rps, 2, 'operátorský strop zníži, nezvýši');
w.d.cfg = {synottip_rps: 1, bookmakers_central: {effective_ceiling_rps: 25, enabled: true}};
assert.equal(new TiposCollector(w.d).state().adaptive_rate.hard_max_rps, 10, 'technický strop platformy 10/s platí nad centrálou');
w = world(ok); c = new TiposCollector(w.d);
assert.equal(c.state().adaptive_rate.workload.overdue, 4, '4 zoznamy športov po termíne');
for (let i = 0; i < 4; i++) await c.step();
assert.equal(c.state().adaptive_rate.workload.overdue, 0, 'po obnove neostáva nič po termíne');

// výsledok sa učí: 4 zoznamy = discovery, detail = refresh; odmietnutý kľúč = invalid
w = world(ok); c = new TiposCollector(w.d); w.plan.wanted.tipos = ['201'];
for (let i = 0; i < 5; i++) await c.step();
assert.deepEqual(c.state().adaptive_rate.allocation, {discovery: 5, refresh: 1}, 'bootstrap sa počíta v triede prvej požiadavky');
w = world(apiOnly((ep, body) => ({Result: body.Token})), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
await c.step();
assert.ok(!JSON.stringify(c.state()).includes(w.issued.tok.slice(0, 8)), 'ani netypický Result nesmie odkryť časť tokenu');
assert.equal(c.state().adaptive_rate.sample_count, 3, 'bootstrap ok + invalid + restricted učenie'); assert.equal(c.state().adaptive_rate.success_rate, 1/3);

// 5xx = prechodná chyba s Retry-After: pauza a nižšie tempo, ale ŽIADNY terminálny zákaz
w = world(apiOnly(() => ({s: 503, retry: '25'})), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
await c.step();
assert.ok(c.blocked()); assert.ok(c.rate < 5);
const pauseUntil = c.state().adaptive_rate.backoff_until;
assert.ok(pauseUntil > w.t, 'Retry-After predlžuje pauzu');
assert.equal(c.state().adaptive_rate.last_adjustment.reason, 'retry_after');
assert.ok(!w.sent.some(x => /__surebet_blocked/.test(x.url)), '5xx nie je zákaz stránky');
const n503 = w.calls.length; w.t += 10;
assert.equal(await c.step(), false); assert.equal(w.calls.length, n503, 'počas pauzy žiadna požiadavka');
w.t = pauseUntil + 1; assert.equal(await c.step(), true, 'po pauze sa pokračuje');

// SYNOTtip: iba celé úspešné okno na minime preučí latenciu. Pauza nepatrí do ďalšieho okna.
{
  const seed = {strikes: 8, baseline: 782, current: 0.25, ceiling: 1};
  const sim = world(ok, {cfg: {synottip_initial_rps: 1}, state: {adaptive_rate: seed}});
  const col = new TiposCollector({...sim.d, site: SITES.synottip, paused: () => sim.t < sim.state.adaptive_rate.backoff});
  const rate = col.limiter, start = sim.t, brakes = [];
  rate.useTransportTiming();
  sim.t += 4;
  col.step = async () => {
    rate.recordTransportTiming(0, 1450);
    rate.observe(sim.t - 1.45, 'ok', 'discovery', true);
    if (rate.paused()) brakes.push([sim.t - start, rate.backoff - sim.t]);
    else sim.t += 1 / col.rate;
    return true;
  };
  await col.run(() => sim.t > start + 2096);
  assert.deepEqual(brakes, [[900,300]]);
  assert.equal(rate.current, seed.current);
  assert.ok(rate.baseline > seed.baseline);
  await col.run(() => sim.t > start + 2110);
  assert.ok(rate.current > seed.current);
  assert.equal(rate.strikes, 0);
}

// Súbežný detail: 503 počas latency môže predĺžiť backoff bez zmeny posledného dôvodu v AdaptiveRate.
for (const seconds of [2, 420]) {
  const sim = world(apiOnly(() => {
    col.limiter.brake(sim.t, 'latency');
    return {s: 503, retry: String(seconds)};
  }));
  const col = new TiposCollector({...sim.d, site: SITES.synottip, paused: () => sim.t < sim.state.adaptive_rate.backoff});
  await col.detail(123);
  const at = sim.t;
  await col.run(() => sim.t > at);
  assert.equal(sim.t, at, 'Retry-After ukončí kartu aj pri súbehu s latency');
  assert.equal(sim.state.adaptive_rate.backoff, at + Math.max(5, seconds));
}

// Odobratie plánu počas brzdy: ani nový pokus, ani nové meracie okno.
{
  const sim = world(ok, {state: {adaptive_rate: {strikes: 7}}});
  const col = new TiposCollector({...sim.d, site: SITES.synottip, paused: () => sim.t < sim.state.adaptive_rate.backoff});
  const at = sim.t;
  col.limiter.brake(at, 'latency');
  assert.equal(await col.run(() => sim.t >= at + 3), 'stopped');
  assert.equal(sim.t, at + 3);
  assert.equal(col.limiter.since, at + 300);
  assert.deepEqual(sim.boots, []);
  assert.deepEqual(sim.calls, []);
  assert.deepEqual(sim.sent, [], 'počas brzdy nesimulovať kontakt so zdrojom');
}

// Lokálne zrušený detail nesmie skrátiť prah troch skutočných chýb po návrate.
{
  const sim = world(apiOnly(() => {
    if (!col.refused) {
      col.limiter.brake(sim.t, 'latency');
      col.refused = 1;
      return 0;
    }
    col.admitted++;
    return 503;
  }));
  const col = new TiposCollector({...sim.d, site: SITES.synottip, networkPaced: true,
    paused: () => sim.t < sim.state.adaptive_rate?.backoff});
  col.admitted = 1;
  await col.detail(123);
  let attempts = 0;
  col.step = async () => {
    await col.detail(124 + attempts++);
    assert.equal(col.limiter.paused(), attempts === 3);
    return true;
  };
  await col.run(() => attempts === 3);
  assert.equal(col.stat.fail, 3);
  assert.equal(col.stat.requests, 4);
  assert.equal(col.limiter.adjustments.at(-1).reason, 'transient_errors');
}

// Odoslanú požiadavku bez odpovede nesmie zatieniť odmietnutie iného permitu.
{
  const sim = world(apiOnly(() => {
    col.admitted++;
    col.limiter.brake(sim.t, 'latency');
    col.refused = 1;
    return 0;
  }));
  const col = new TiposCollector({...sim.d, site: SITES.synottip, networkPaced: true});
  col.admitted = 1;
  await col.detail(123);
  assert.equal(col.stat.fail, 1);
  assert.equal(col.pageFail, 1);
  assert.equal(col.limiter.streak, 1);
}

// tri prechodné chyby za sebou = pruh sa spomalí aj bez Retry-After
w = world(apiOnly(() => 500), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
for (let i = 0; i < 3; i++) { await c.step(); w.t += 11; }          // zoznam športu je splatný po listSec
assert.equal(w.calls.length, 3); assert.ok(c.rate < 5);
assert.equal(c.state().adaptive_rate.last_adjustment.reason, 'transient_errors');

// 401 = terminálny stav: 30 min stop, 75 % tempa, hlásenie bráne, karta sa NEotvára znova (žiadne opakovanie)
w = world(apiOnly(() => 401), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
assert.equal(await c.step(), true);
assert.ok(c.blocked()); assert.equal(c.rate, 3.75);
assert.ok(Math.abs(c.blockedUntil - 1000.2 - 1800) < 0.15, '30 min stop od odmietnutej odpovede');
assert.deepEqual(w.sent.find(x => x.url === TIPOS_ORIGIN + '/__surebet_blocked').data, {status: 401, until: c.blockedUntil * 1000});
assert.equal(c.state().err, 'HTTP 401'); assert.equal(c.state().last_status, 401); assert.equal(c.denied, 0);
const n401 = w.calls.length; w.t += 60;
let guard = 0;
assert.equal(await c.run(() => ++guard > 3), 'stopped', 'terminálny HTTP stav kartu neotvára znova');
assert.equal(w.calls.length, n401); assert.equal(c.denied, 0);

// overovacia HTML stránka = zákaz „challenge“ (brána z neho spraví trvalý miestny zákaz)
w = world(apiOnly(() => ({s: 200, t: '<!doctype html><html>overenie</html>'})), {cfg: {tipos_sports: [28]}}); c = new TiposCollector(w.d);
assert.equal(await c.step(), true);
assert.ok(c.blocked()); assert.equal(c.state().err, 'HTTP challenge');
assert.equal(w.sent.find(x => x.url === TIPOS_ORIGIN + '/__surebet_blocked').data.status, 'challenge');
const nCh = w.calls.length; w.t += 60;
guard = 0; assert.equal(await c.run(() => ++guard > 3), 'stopped'); assert.equal(w.calls.length, nCh);

// SynotTip 401 = terminálny zákaz ako 403/407/429/overovacia stránka (rozhodnutie prevádzky): žiadne preskočenie,
// žiadna obnova relácie, žiadne nové načítanie stránky, žiadne opakovanie – ani pri relácii, ktorá predtým
// úspešne odpovedala. Natívne sporadické 401 z 29. 11. 2026 sa už ako výnimka neakceptujú: jediná 401 ukončí
// zber na 30 min, hlási sa bráne a tempo klesne na 75 % (rovnaká cesta ako pri ostatných zákazoch).
const synWorld = (mode, state) => {
  const x = world(apiOnly((ep, body) => (mode.s === 200 ? ok(ep, body) : {s: mode.s})), {cfg: {synottip_sports: [28]}, state});
  x.d.site = SITES.synottip; return x;
};
const synBlocked = x => x.sent.find(i => i.url === SITES.synottip.origin + '/__surebet_blocked');
const synStep = async (x, col, s) => { mode.s = s; x.t += 11; assert.equal(await col.step(), true); };
let mode = {s: 200};
w = synWorld(mode); c = new TiposCollector(w.d);
assert.equal(await c.step(), true); assert.equal(w.calls.length, 1);
await synStep(w, c, 401);
assert.equal(w.calls.length, 2, '401 spotrebuje len svoju požiadavku, nič sa neopakuje');
assert.equal(synBlocked(w).data.status, 401);
assert.equal(synBlocked(w).data.operation, 'GetWebStandardEvents');
assert.equal(synBlocked(w).data.category, 28);
assert.ok(c.blocked()); assert.equal(c.rate, 0.75, 'terminálny stav: tempo na 75 %');
assert.equal(c.state().err, 'HTTP 401'); assert.equal(c.state().last_status, 401);
assert.equal(w.state.renewals, undefined); assert.equal(w.state.fresh401, undefined);
const n401t = w.calls.length; w.t += 60;
guard = 0;
assert.equal(await c.run(() => ++guard > 3), 'stopped', 'zákaz kartu neotvára znova');
assert.equal(w.calls.length, n401t, 'po 401 žiadna ďalšia požiadavka');
assert.equal(await c.step(), false);
// 401 skôr než prvá úspešná odpoveď: rovnaký terminálny stav, žiadna obnova novou stránkou
mode = {s: 401}; w = synWorld(mode); c = new TiposCollector(w.d);
assert.equal(await c.step(), true);
assert.equal(synBlocked(w).data.status, 401); assert.ok(c.blocked());
guard = 0; assert.equal(await c.run(() => ++guard > 3), 'stopped'); assert.equal(w.calls.length, 1);
// uložené kľúče starých obnov (renewals/fresh401) sa ignorujú – nový zberač ich nenesie ani nezapisuje
mode = {s: 200}; w = synWorld(mode, {renewals: [400, 500, 600, 700, 800, 900], fresh401: 1}); c = new TiposCollector(w.d);
assert.equal(c.renewals, undefined); assert.equal(c.fresh401, undefined); assert.equal(c.reload, undefined);
await c.step();
assert.equal(w.state.fresh401, 1, 'staré kľúče sa nemazú, len sa nečítajú'); assert.ok(!w.saved.some(o => 'renewals' in o || 'fresh401' in o), 'nové kľúče sa nezapisujú');
// 403/407/429 a overovacia stránka ostávajú pre SynotTip terminálne bez obnovy
for (const s of [403, 407, 429, 'challenge']) {
  mode = {s: 200}; w = synWorld(mode); c = new TiposCollector(w.d);
  await c.step(); await synStep(w, c, s);
  assert.equal(synBlocked(w).data.status, s, s + ' = trvalý zákaz');
}
// 401 v strede stránkovanej dávky: stránka 1 ide na server, 401 preruší dávku (brána podľa
// neúplnej dávky nič neodstráni) a je to terminálny zákaz – dávka sa nikdy nedokončí.
{
  const ww = world((ep, body) => ({Result: 1, Token: body.Token, ReturnValue: body.Skip === 0 ? listPage(2, 3) : listPage(1, 3)}),
    {cfg: {synottip_sports: [28], synottip_page_size: 2, synottip_max_pages: 5, synottip_list_sec: 5}});
  ww.d.site = SITES.synottip;
  const cc = new TiposCollector(ww.d);
  assert.equal(await cc.step(), true);
  assert.equal(ww.calls.length, 2, 'plná dávka: 2 stránky');
  ww.sent.length = 0; ww.calls.length = 0;
  ww.d.evalAsync = async expr => {
    const path = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
    const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
    ww.calls.push({ep: path.replace(API, ''), body, t: ww.t});
    ww.t += 0.1;
    if (body.Skip === 2) return JSON.stringify({s: 401});
    return JSON.stringify({s: 200, t: JSON.stringify({Result: 1, Token: body.Token, ReturnValue: body.Skip === 0 ? listPage(2, 3) : listPage(1, 3)})});
  };
  ww.t += 6;
  assert.equal(await cc.step(), true, 'dávka s 401 v strede sa preruší');
  assert.equal(ww.calls.length, 2);
  assert.deepEqual(ww.calls.map(x => x.body.Skip), [0, 2]);
  const upsMid = ww.sent.filter(x => /GetWebStandardEvents$/.test(x.url)).map(x => JSON.parse(x.body));
  assert.equal(upsMid.length, 1, 'brána dostane len prvú stránku; neúplnú dávku nič neodstráni');
  assert.equal(upsMid[0].page, 0);
  assert.equal(cc.events, 3);
  assert.equal(synBlocked(ww).data.status, 401, '401 v strede dávky = trvalý zákaz');
  const incident = ww.state.last_upstream_401;
  assert.equal(incident.request.operation, 'GetWebStandardEvents');
  assert.equal(incident.request.skip, 2);
  assert.equal(incident.last_success.skip, 0);
  assert.equal(incident.request.mode, 'full');
  assert.ok(!JSON.stringify(incident).includes('"Token"'));
  assert.ok(cc.blocked());
  const nMid = ww.calls.length; ww.t += 60;
  guard = 0; assert.equal(await cc.run(() => ++guard > 3), 'stopped');
  assert.equal(ww.calls.length, nMid, 'po zákaze nič nebeží');
}

// F2 proti syntetickému protobufu so skutočnou schémou Event.Date.
{
  const hour = 3600e3, day3 = 72 * hour;
  const atMs = s => Number(/\d+/.exec(s)[0]);
  const warm = (w, c) => {
    for (let i = 0; i < 20; i++) c.limiter.observe(w.t - 0.1, 'ok', 'discovery');
  };
  function football(options = {}, respond = () => ({})) {
    const w = world((_, body) => {
      const {ids, total, date, denied} = respond(body);
      if (denied) return denied;
      return {Result: 1, ReturnValue: listPage(0, total ?? 3, {
        ids: ids ?? (body.Skip ? [2] : [0, 1]),
        date: body.From && date !== null ? (date ?? atMs(body.From) + 3600e3) : undefined,
      })};
    }, {cfg: {synottip_sports: [28], synottip_f2_sports: [28], synottip_page_size: 2,
      synottip_rps: 1, synottip_max_pages: 3, ...options}});
    w.d.site = SITES.synottip;
    let ack = true;
    const upload = w.d.upload;
    w.d.upload = async item => {
      await upload(item);
      if (!item.url.endsWith('/GetWebStandardEvents')) return;
      const meta = JSON.parse(item.body);
      if (ack && meta.CategoryID === '28' && meta.Skip === 2) {
        if (meta.From) w.plan.filtered_pass = {synottip: {'28': [meta.full_pass, 'filtered']}};
        else w.plan.full_pass = {synottip: {'28': String(meta.pass)}};
      }
    };
    w.dropFinalAck = () => { ack = false; };
    const collector = new TiposCollector(w.d);
    warm(w, collector);
    return [w, collector];
  }
  const sent = w => w.sent.filter(x => x.url.endsWith('/GetWebStandardEvents')).map(x => JSON.parse(x.body));

  // Po zmene ponuky musí nové GameIds najprv potvrdiť plné kolo, až potom môže nasledovať F2.
  const [changed, growing] = football();
  growing.games.set(28, [...GAME_IDS[28], 99999]);
  await growing.list(28);
  changed.t += 47;
  await growing.list(28);
  changed.t += 47;
  await growing.list(28);
  const scopes = sent(changed);
  assert.notDeepEqual(scopes[0].GameIds, scopes[2].GameIds);
  assert.deepEqual(scopes.map(p => !!p.From), [false, false, false, false, true, true]);
  assert.deepEqual(scopes[4].GameIds, scopes[2].GameIds);
  assert.equal(scopes[4].full_pass, String(scopes[2].pass));

  // Okno prechádza jarnou zmenou času v Bratislave. Každá strana má rovnaké epochové medze.
  const [steady, normal] = football();
  steady.t = Date.parse('2026-03-28T12:00:00Z') / 1000;
  steady.state.catAt = steady.t;
  normal.catAt = steady.t;
  for (let round = 0; round < 4; round++) {
    await normal.step();
    steady.t += 47;
  }
  const pairs = steady.calls.map(x => x.body);
  assert.deepEqual(pairs.map(b => [b.Skip, !!b.From]), [[0, false], [2, false], [0, true], [2, true],
    [0, false], [2, false], [0, true], [2, true]]);
  for (const i of [2, 6]) {
    const [a, b] = pairs.slice(i, i + 2);
    assert.equal(a.From, b.From);
    assert.equal(a.To, b.To);
    assert.equal(atMs(a.To) - atMs(a.From), day3);
    assert.deepEqual(a.GameIds, pairs[0].GameIds);
    assert.equal(a.Top, 2);
    for (const j of [i, i + 1]) {
      const meta = sent(steady)[j];
      assert.equal(meta.From, pairs[j].From);
      assert.equal(meta.To, pairs[j].To);
      assert.equal(meta.full_pass, String(sent(steady)[i - 1].pass));
      assert.ok(!('pass' in meta) && !('page' in meta) && !('Token' in meta));
    }
  }
  assert.ok(sent(steady)[0].pass && sent(steady)[0].pass === sent(steady)[1].pass);
  assert.equal(normal.events, 3);

  for (const [options, reduce, elapsed] of [
    [{synottip_f2_sports: []}, false, 47], [{synottip_full: false}, false, 47],
    [{}, true, 47], [{}, false, 185],
  ]) {
    const [w, c] = football(options);
    await c.list(28);
    w.t += elapsed;
    if (reduce) c.limiter.current = 0.01;          // rotácia sa do TTL nezmestí
    await c.list(28);
    assert.ok(w.calls.every(x => !x.body.From));
  }

  const [recovering, belowInitial] = football();
  await belowInitial.list(28);
  recovering.t += 47;
  belowInitial.limiter.current = 0.65;
  await belowInitial.list(28);
  assert.deepEqual(recovering.calls.map(x => !!x.body.From), [false, false, true, true],
    'zdravá rotácia s rezervou funguje pod počiatočnou rýchlosťou');

  const [unhealthy, badLatency] = football();
  badLatency.limiter.baseline = 500;
  await badLatency.list(28);
  unhealthy.t += 47;
  for (let i = 0; i < 10; i++) badLatency.limiter.observe(unhealthy.t - 2, 'ok', 'discovery');
  await badLatency.list(28);
  assert.ok(unhealthy.calls.every(x => !x.body.From), 'aktuálny výkyv p95 je dôvod na plné kolo aj pri 1/s');

  const [unmeasured, incompleteCoverage] = football({synottip_sports: [28, 31]});
  await incompleteCoverage.list(28);
  unmeasured.t += 47;
  await incompleteCoverage.list(28);
  assert.ok(unmeasured.calls.every(x => !x.body.From), 'neznáme trvanie aktívnej kategórie nesmie vstúpiť do odhadu');

  const [unacked, noAck] = football();
  await noAck.list(28);
  unacked.dropFinalAck();                         // upload resolves, gateway never completes this pass
  await noAck.list(28);                           // first pass did qualify for its filtered round
  await noAck.list(28);                           // next full pass has no acknowledgment
  await noAck.list(28);
  assert.deepEqual(unacked.calls.filter(x => x.body.Skip === 0).map(x => !!x.body.From),
    [false, true, false, false]);

  const [deadline, reserved] = football();
  await reserved.list(28);
  deadline.t += 100;
  await reserved.list(28);
  assert.ok(deadline.calls.at(-1).body.From);
  deadline.t = 1285;
  reserved.catAt = deadline.t - CATALOGUE_SEC;
  await reserved.step();
  assert.equal(deadline.calls.at(-1).ep, 'GetWebStandardEvents');
  assert.ok(!deadline.calls.at(-1).body.From, 'plné kolo pred splatným katalógom pri hranici expirácie');

  const [slow, cutoff] = football({synottip_max_pages: 20}, b => {
    if (!b.From) return {};
    slow.t += 19;                               // platné stránky, no súčet ich trvania vyčerpá rezervu
    return {total: 40, ids: [b.Skip, b.Skip + 1]};
  });
  await cutoff.list(28);
  slow.t += 100;
  assert.equal(await cutoff.list(28), null);
  const filtered = slow.calls.filter(x => x.body.From);
  assert.ok(filtered.length > 1 && filtered.length < 20);
  await cutoff.step();
  assert.equal(slow.calls.at(-1).body.From, undefined);

  // reálne sériové plánovanie pri strope 1/s: odstup začiatkov požiadaviek ≥ 1 s, nikdy nie dve naraz
  const [paced, pc] = football({synottip_sports: [28, 31], synottip_f2_sports: [], synottip_list_sec: 5});
  for (let i = 0; i < 8; i++) { if (!(await pc.step())) paced.t += 0.5; }
  for (let i = 1; i < paced.calls.length; i++) assert.ok(paced.calls[i].t - paced.calls[i - 1].t >= 1 - 1e-9,
    'odstup začiatkov požiadaviek ≥ 1 s: ' + (paced.calls[i].t - paced.calls[i - 1].t));
  assert.ok(paced.maxBusy <= 1, 'nikdy nie dve požiadavky naraz');
  assert.equal(pc.rate, 1);

  // All-sport: opt-in na KAŽDÚ kategóriu, ktorá má vlastné potvrdené plné kolo (plán `full_pass.<cat>`).
  const cats = [28, 31, 2, 5, 43];
  const multiCfg = {synottip_sports: cats, synottip_f2_sports: cats, synottip_page_size: 2, synottip_rps: 1, synottip_max_pages: 3};
  const [multi, mc] = (() => {
    const w = world((_, body) => ({Result: 1, ReturnValue: listPage(0, 3, {ids: body.Skip ? [2] : [0, 1],
      date: body.From ? Number(/\d+/.exec(body.From)[0]) + 3600e3 : undefined})}), {cfg: multiCfg});
    w.d.site = SITES.synottip;
    const upload = w.d.upload;
    w.d.upload = async item => { await upload(item);
      if (!item.url.endsWith('/GetWebStandardEvents')) return;
      const meta = JSON.parse(item.body);
      if (meta.Skip === 2 && meta.pass) (w.plan.full_pass ??= {}).synottip ??= {}, w.plan.full_pass.synottip[meta.CategoryID] = String(meta.pass);
    };
    const collector = new TiposCollector(w.d);
    warm(w, collector);
    return [w, collector];
  })();
  for (const id of cats) await mc.list(id);
  multi.t += 47;
  for (const id of cats) await mc.list(id);
  const fromByCat = {};
  for (const call of multi.calls) if (call.body.From) (fromByCat[call.body.CategoryID] ??= []).push(true);
  assert.deepEqual(Object.keys(fromByCat).sort(), cats.map(String).sort(), 'filtered kolo prebehlo pre všetky opt-in kategórie');
  // Kategória bez opt-in ostáva plná aj pri rovnakom kóde.
  const [unproven, inventory] = football({synottip_f2_sports: [28], synottip_sports: [179]});
  await inventory.list(179); unproven.t += 47; await inventory.list(179);
  assert.ok(unproven.calls.every(x => !x.body.From));

  // HTTP 400 = server nepodporuje filter pre TÚTO kategóriu (nie prístupový zákaz): žiadny stop,
  // najbližšie kolo plné, ostatné kategórie pokračujú filtrované.
  const [bad400, c400] = football({}, b => b.From ? {denied: 400} : {});
  await c400.list(28);
  bad400.t += 47; await c400.list(28);
  assert.ok(!c400.blocked() && c400.blockedUntil === 0, '400 nesmie spustiť 30-min stop');
  assert.ok(c400.f2BadCat.has(28));
  await c400.list(28);
  assert.ok(bad400.calls.at(-1).body.From === undefined, 'po 400 ide plné kolo a kategória ostáva plná do reštartu');

  // Brána odmietla všetky zmeny (napr. DetailCount alebo vynechaný známy zápas).
  const [rejected, fallback] = football();
  await fallback.list(28);
  rejected.t += 47;
  await fallback.list(28);
  const proof = rejected.plan.filtered_pass.synottip['28'];
  proof[1] = 'fallback';
  rejected.t += fallback.listSec;
  assert.deepEqual(fallback.next(), ['list', 28]);
  await fallback.step();
  assert.equal(rejected.calls.at(-1).body.From, undefined);

  for (const response of [
    body => ({ids: [0]}),                     // duplikát druhej strany
    body => ({total: 4, ids: [2]}),           // zmena deklarovaného počtu
    body => ({ids: [], total: 3}),            // nečakaný koniec
    body => ({date: atMs(body.To), ids: [2]}), // presne na vylúčenej pravej hranici
    body => ({date: null, ids: [2]}),           // neoveriteľný čas
  ]) {
    const [w, c] = football({}, b => b.From && b.Skip ? response(b) : {});
    await c.list(28);
    w.t += 47;
    await c.list(28);
    assert.equal(sent(w).length, 3, 'neplatná druhá stránka nesmie na bránu');
    await c.list(28);
    assert.ok(w.calls.slice(-2).every(x => !x.body.From));
  }

  const [incomplete, missing] = football({}, b => b.Skip ? {total: 5} : {});
  await missing.list(28);
  await missing.list(28);
  assert.ok(incomplete.calls.every(x => !x.body.From), 'neúplná plná dávka nepripraví filter');

  const [broken, retryFull] = football();
  await retryFull.list(28);
  const upload = broken.d.upload;
  broken.d.upload = async () => { throw Error('upload'); };
  await assert.rejects(retryFull.list(28), /upload/);
  broken.d.upload = upload;
  await retryFull.list(28);
  assert.ok(broken.calls.slice(-2).every(x => !x.body.From));

  for (const denied of [403, 429]) {
    const [w, c] = football({}, b => b.From ? {denied} : {});
    await c.list(28);
    await c.list(28);
    assert.equal(await c.step(), false);
    assert.equal(w.calls.length, 3);
    assert.equal(w.sent.at(-1).data.status, denied);
  }
}
// ---- Aktívna cielená revalidácia (C4) pre Synottip: verify položky brány cez createVerifyPoller ----
{
  // syntetický detail GetWebStandardEventExt (schéma app.min.js): Ext pole 1 EventResp -> pole 1 EventTree
  // -> pole 1 šport -> pole 4 krajina -> pole 2 liga -> Base pole 5 zápas; Event pole 6 GameGroups -> pole 3
  // Games -> pole 6 Details (Detail pole 1 ID varint, pole 4 Odds -> pole 1 TipID reťazec).
  const odds = tips => Buffer.concat(tips.map(t => pb(4, pb(1, Buffer.from(String(t))))));
  const pbDetail = (id, tips) => pb(6, Buffer.concat([pb(1, id), odds(tips)]));
  const detailRv = (eventId, details) => {
    const games = pb(3, Buffer.concat(details.map(([id, tips]) => pbDetail(id, tips))));
    const ev = Buffer.concat([pb(1, eventId), pb(2, Buffer.from('Zapas')), pb(6, games)]);
    const league = pb(1, Buffer.concat([pb(1, Buffer.from('10')), pb(2, Buffer.from('Liga')), pb(5, ev)]));
    const sport = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('28')), pb(2, Buffer.from('Futbal'))])), pb(4, Buffer.concat([pb(1, pb(1, Buffer.from('21'))), pb(2, league)]))]);
    return Buffer.concat([pb(1, pb(1, pb(1, sport)))]).toString('base64');
  };
  const det = detailRv(4321, [[111, ['1', 'x', '2']], [222, ['over', 'under']]]);
  // rovnaký parser proti bajtovo reálnym záznamom detailov (offline, bez siete): presné natívne ID zápasu
  // a počty trhov/výberov zapisujú fixtures synottip balíka
  const {readFileSync} = await import('node:fs');
  const {gunzipSync} = await import('node:zlib');
  const FIXD = new URL('../../surebet/bookmakers/synottip/fixtures/', import.meta.url);
  for (const [name, eid, markets, selections] of [['prematch_ext_3925289', 3925289, 194, 754], ['probe_ext_3906268', 3906268, 74, 202],
    ['probe_ext_3966550', 3966550, 72, 185], ['probe_ext_3990278', 3990278, 65, 141], ['probe_ext_3993929', 3993929, 12, 28]]) {
    const rec = JSON.parse(gunzipSync(readFileSync(new URL(name + '.json.gz', FIXD))));
    const c = detailContents(rec.response.ReturnValue);
    assert.ok(c && c.eventId === eid && c.marketIds.length === markets && c.selectionIds.length === selections,
      name + ': natívne ID a počty trhov/výberov z reálneho záznamu');
  }

  assert.deepEqual(detailContents(det), {eventId: 4321, marketIds: ['111', '222'], selectionIds: ['1', 'x', '2', 'over', 'under'],
    selectionsByMarket: {'111': ['1', 'x', '2'], '222': ['over', 'under']}});
  assert.equal(detailContents(Buffer.from('cudzie').toString('base64')), null, 'nečitateľná odpoveď = null');
  assert.equal(detailContents(listPage(1, 1)), null, 'zoznam (bez Ext obalu) nie je detail');

  // verifyFixture: cielený detail cez ten istý rozpočet; výsledok berie do úvahy žiadané trhy/výbery
  const verifyWorld = (rv, extra = {}) => {
    const x = world((ep, body) => ep === INIT_API ? ok(ep, body) : ({Result: 1, Token: body.Token, ReturnValue: ep === 'GetWebStandardEventExt' ? rv : listPage(1, 1)}),
      {cfg: {synottip_sports: [28], synottip_list_sec: 1000}, ...extra});
    x.d.site = SITES.synottip; return x;
  };
  w = verifyWorld(det); c = new TiposCollector(w.d);
  const bad = await c.verifyFixture({fixture_id: '12x3'});
  assert.equal(bad.ok, false); assert.equal(bad.status, 'invalid_request'); assert.equal(w.calls.length, 0, 'neplatné ID nežiada');
  const late = await c.verifyFixture({fixture_id: '4321', deadline_at: w.t - 1});
  assert.equal(late.ok, false); assert.equal(late.status, 'timeout'); assert.equal(w.calls.length, 0, 'po termíne sa nežiada');
  const item = {request_id: 'r1', fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: w.t + 4};
  const res = await c.verifyFixture(item);
  assert.equal(res.ok, true); assert.equal(res.status, 'refreshed');
  assert.equal(w.calls.length, 1); assert.equal(w.calls[0].ep, 'GetWebStandardEventExt'); assert.equal(w.calls[0].body.EventID, 4321);
  assert.ok(w.sent.some(x => /GetWebStandardEventExt$/.test(x.url)), 'detail ide na bránu rovnako ako bežný');
  assert.equal(c.stat.verifyOk, 1); assert.equal(c.state().verify_ok, 1);
  // žiadaný trh/výber, ktorý detail neobsahuje: čerstvé pozorovanie, ale ok = false
  const miss = await c.verifyFixture({fixture_id: '4321', market_ids: ['999'], force_fresh: true, deadline_at: w.t + 4});
  assert.equal(miss.ok, false); assert.equal(miss.status, 'missing_markets');
  const missSel = await c.verifyFixture({fixture_id: '4321', selection_ids: ['1', 'neexistuje'], force_fresh: true, deadline_at: w.t + 4});
  assert.equal(missSel.ok, false); assert.equal(missSel.status, 'missing_markets');
  // krížové párovanie: výber 'over' existuje len na trhu 222, žiadaný trh je 111 – pozorovanie ho nepokrýva
  const cross = await c.verifyFixture({fixture_id: '4321', market_ids: ['111'], selection_ids: ['over'], force_fresh: true, deadline_at: w.t + 4});
  assert.equal(cross.ok, false); assert.equal(cross.status, 'missing_markets', 'výber cudzieho trhu nepokrýva žiadaný trh');
  // správne vlastníctvo: výber 'over' na trhu 222 pokryje; pri žiadosti bez trhov stačí prítomnosť kdekoľvek
  const own = await c.verifyFixture({fixture_id: '4321', market_ids: ['222'], selection_ids: ['over'], force_fresh: true, deadline_at: w.t + 4});
  assert.equal(own.ok, true); assert.equal(own.status, 'refreshed');
  const bare = await c.verifyFixture({fixture_id: '4321', selection_ids: ['over'], force_fresh: true, deadline_at: w.t + 4});
  assert.equal(bare.ok, true, 'bez žiadaných trhov stačí prítomnosť výberu v zápase');
  // detail iného zápasu (iné EventId): ok = false, nahrávka sa ale odovzdá – brána ju odmietne vlastnou kontrolou
  const wx2 = verifyWorld(detailRv(9999, [[111, ['1']]])), cx2 = new TiposCollector(wx2.d);
  const alien = await cx2.verifyFixture({fixture_id: '4321', deadline_at: wx2.t + 4});
  assert.equal(alien.ok, false); assert.equal(alien.status, 'mismatched_fixture');
  assert.equal(wx2.sent.filter(x => /GetWebStandardEventExt$/.test(x.url)).length, 1);
  // čerstvosť bez novej požiadavky: detail v rámci max_confirmed_age_sec s dokrytými trhmi/výbermi
  const wx3 = verifyWorld(det), cx3 = new TiposCollector(wx3.d);
  await cx3.verifyFixture({fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: wx3.t + 4});
  const nFresh = wx3.calls.length;
  wx3.t += 10;
  const fresh = await cx3.verifyFixture({fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: wx3.t + 4});
  assert.equal(fresh.ok, true); assert.equal(fresh.status, 'fresh_enough');
  assert.equal(wx3.calls.length, nFresh, 'čerstvý detail sa nežiada znova');
  // force_fresh vyžaduje nové potvrdenie
  const forced = await cx3.verifyFixture({fixture_id: '4321', market_ids: ['999'], force_fresh: true, deadline_at: wx3.t + 4});
  assert.equal(forced.ok, false); assert.equal(wx3.calls.length, nFresh + 1, 'force_fresh žiada znova');
  const forcedOk = await cx3.verifyFixture({fixture_id: '4321', market_ids: ['111'], force_fresh: true, deadline_at: wx3.t + 4});
  assert.equal(forcedOk.ok, true); assert.equal(forcedOk.status, 'refreshed');
  // poškodený detail zruší predchádzajúce čerstvé potvrdenie – verify už nemôže odpovedať z cache
  const wxI = verifyWorld(det), cxI = new TiposCollector(wxI.d);
  await cxI.verifyFixture({fixture_id: '4321', market_ids: ['111'], deadline_at: wxI.t + 30});
  assert.ok(cxI.verifyCache.has('4321'), 'po platnom detaile cache drží záznam');
  wxI.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({Result: 1, Token: 'tok', ReturnValue: Buffer.from('cudzie').toString('base64')})});
  await cxI.verifyFixture({fixture_id: '4321', market_ids: ['111'], force_fresh: true, deadline_at: wxI.t + 30});
  assert.equal(cxI.verifyCache.has('4321'), false, 'nečitateľný detail ruší staré potvrdenie');
  const gone = await cxI.verifyFixture({fixture_id: '4321', market_ids: ['111'], deadline_at: wxI.t + 30});
  assert.equal(gone.status === 'fresh_enough', false, 'bez záznamu sa neodpovedá zo starého pozorovania');
  // čas pozorovania sa zaznamená pred odovzdaním (captured_at zodpovedá príjatiu, nie fronte uploadu)
  const wxC = verifyWorld(det), cxC = new TiposCollector(wxC.d);
  await cxC.verifyFixture({fixture_id: '4321', deadline_at: wxC.t + 30});   // založenie relácie (bootstrap) a prvé potvrdenie
  wxC.d.upload = async item => { wxC.t += 5; wxC.sent.push(item); };
  wxC.sent.length = 0;
  const before = wxC.t;
  await cxC.verifyFixture({fixture_id: '4321', force_fresh: true, deadline_at: wxC.t + 30});
  const up = wxC.sent.find(x => /GetWebStandardEventExt$/.test(x.url));
  assert.ok(up.captured_at < before + 5 && up.captured_at > before, 'captured_at = čas príjatia (po seriovej pauze 1/s), nie dokončenie uploadu (+5 s): ' + (up.captured_at - before));
  assert.equal(cxC.lastDetail.get('4321'), up.captured_at, 'čerstvosť detailu ide od pozorovania');
  // cache je ohraničená: po preplnení zostávajú len najnovšie zápasy
  const wxB = verifyWorld(det), cxB = new TiposCollector(wxB.d);
  for (let i = 0; i < 135; i++) {
    const fid = 9000 + i;
    wxB.d.evalAsync = async () => JSON.stringify({s: 200, t: JSON.stringify({Result: 1, Token: 'tok', ReturnValue: detailRv(fid, [[111, ['1']]])})});
    await cxB.verifyFixture({fixture_id: String(fid), deadline_at: wxB.t + 30});
    wxB.t += 1.1;
  }
  assert.ok(cxB.verifyCache.size <= 128, 'cache drží najviac 128 záznamov: ' + cxB.verifyCache.size);
  assert.ok(cxB.verifyCache.has('9134') && !cxB.verifyCache.has('9000'), 'najnovšie zostávajú, najstaršie vypadli');
  // súbežné požiadavky na ten istý zápas zdieľajú jednu upstream požiadavku (dedup podľa EventID)
  const wx4 = verifyWorld(det), cx4 = new TiposCollector(wx4.d);
  const p1 = cx4.verifyFixture({fixture_id: '4321', deadline_at: wx4.t + 30});
  const p2 = cx4.verifyFixture({fixture_id: '4321', deadline_at: wx4.t + 30});
  const [r1x, r2x] = await Promise.all([p1, p2]);
  assert.equal(wx4.calls.filter(x => x.ep === 'GetWebStandardEventExt').length, 1, 'jedna upstream požiadavka pre dvoch čakateľov');
  assert.ok(r1x.ok && r2x.ok); assert.ok(r2x.deduplicated, 'druhý čakateľ zdieľa let');
  assert.equal(wx4.sent.filter(x => /GetWebStandardEventExt$/.test(x.url)).length, 1, 'na bránu ide detail raz');
  // verify detail spotrebuje ten istý rozpočet: odstup vlastných požiadaviek drží limiter (1/s)
  const wx5 = verifyWorld(det), cx5 = new TiposCollector(wx5.d);
  await cx5.verifyFixture({fixture_id: '4321', deadline_at: wx5.t + 30});
  await cx5.verifyFixture({fixture_id: '4321', force_fresh: true, deadline_at: wx5.t + 30});
  const detCalls = wx5.calls.filter(x => x.ep === 'GetWebStandardEventExt');
  assert.ok(detCalls[1].t - detCalls[0].t >= 1 - 1e-9, 'druhá verify požiadavka čakala na tempo 1/s: ' + (detCalls[1].t - detCalls[0].t));
  // poller: by_site položka sa vybaví a výsledok sa pošle späť
  const wx6 = verifyWorld(det), cx6 = new TiposCollector(wx6.d);
  assert.equal(cx6.verifyPoller, null, 'bez api sa poller nezapne');
  const posted = [], vbody = {at: wx6.t, by_site: {synottip: [{request_id: 'r9', fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: wx6.t + 30}]}};
  const mockApi = async (path, opts) => {
    if (path === '/api/ingest-verify') return {ok: true, text: async () => JSON.stringify(vbody)};
    posted.push(JSON.parse(opts.body)); return {ok: true, text: async () => '{}'};
  };
  cx6.d.api = mockApi; cx6.attachVerifyPoller();
  // poradie dôkazu: capture detailu musí byť v upload fronte hotový ešte pred verify-result (brána ho hodnotí zo store)
  const order = [];
  wx6.d.upload = async item => { order.push('upload:' + (item.url.match(/\w+$/) || ['?'])[0]); wx6.sent.push(item); };
  const push0 = Array.prototype.push;
  Array.prototype.push = function (...a) { if (this === posted) order.push('result'); return push0.apply(this, a); };
  const pres = await cx6.verifyPoller.pollOnce();
  Array.prototype.push = push0;
  assert.deepEqual(pres, {polled: true, handled: 1});
  assert.deepEqual(posted, [{request_id: 'r9', ok: true}]);
  assert.deepEqual(order, ['upload:GetWebStandardEventExt', 'result'], 'capture detailu predchádza verify-result');

  const priority = world(apiOnly((ep, b) => ({Result: 1, ReturnValue: listPage(1, 1, {ids: [Number(b.CategoryID)]})})),
    {cfg: {synottip_sports: [28, 31], synottip_f2_sports: [28, 31]}});
  priority.d.site = SITES.synottip;
  const race = new TiposCollector(priority.d);
  await race.list(28); await race.list(31); priority.t += 20;
  const hint = {stale: true, fixtures: {'931': {identity_provenance: 'verified_anchor', multiplier: 0.35}}};
  priority.plan.overlap = {synottip: hint};
  assert.deepEqual(race.next(), ['list', 28]);
  hint.stale = false;
  assert.deepEqual(race.next(), ['list', 31], 'overený prekryv môže predbehnúť podobne starú dávku');
  await race.step(); priority.t += 20;
  assert.deepEqual(race.next(), ['list', 28], 'prekryv nevytlačí starú dávku');

  // SYNOTtip: veky plných kôl v sekundách (krajné skupiny v rámci pozorovaných rozsahov).
  // Druhý beh začína bez časov a získa prekryv až počas zberu. Katalóg je v oboch stabilný.
  for (const {cold, rps, grants, background} of [
    {cold: false, rps: 0.528, grants: 1235, background: 20},
    {cold: true, rps: 0.616, grants: 702, background: 12},
  ]) {
    const ages = [2223, 2223, 2222, 2221, 2220, 2220, 1816, 1494, 637, 539, 538, 528,
      430, 353, 352, 352, 173, 173, 172, 172, 42, 36, 31, 25];
    const sports = ages.map((_, i) => 200 + i), start = 5000;
    const catalogue = cats(...sports.map(id => [id, 1]));
    const last = ages.map(age => cold ? start : start - age), full = ages.map(() => 0);
    const gaps = [], hotGaps = [], verify = [], firstHot = [];
    const hotDetail = detailRv(20900, [[111, ['2']]]);
    const sizes = [...Array(20).fill(36), cold ? 204 : 201, 151, 121, 101]; // 1 297 / 1 294 udalostí, 29 strán
    const pages = sizes.map((size, i) => Array.from({length: Math.ceil(size / 100)}, (_, p) =>
      listPage(0, size, {category: String(sports[i]), date: (start + 3600) * 1000,
        ids: Array.from({length: Math.min(100, size - p * 100)}, (_, j) => i * 1000 + p * 100 + j)})));
    const sim = world((ep, b, w) => {
      w.t = start + (w.calls.length + w.boots.length) / rps;
      if (ep === INIT_API) return ok(ep, b);
      if (ep === 'GetWebStandardCategories') return {Result: 1, ReturnValue: catalogue};
      if (ep === 'GetWebStandardEventExt') return {Result: 1, ReturnValue: hotDetail};
      return {Result: 1, ReturnValue: pages[b.CategoryID - 200][b.Skip / 100]};
    }, {state: {catalogue: sports, catAt: 0}, cfg: {synottip_f2_sports: [...sports, 224, 225],
      synottip_rps: 1.652, bookmakers_central: {effective_ceiling_rps: 1.652}}});
    sim.t = start;
    sim.d.site = SITES.synottip;
    sim.d.networkPaced = true;
    sim.plan.full_pass = {synottip: {}};
    const fixtures = {};
    if (cold) {
      for (let i = background; i < sports.length; i++) {
        fixtures[900 + i * 1000] = {bookmaker_count: 2, identity_provenance: 'verified_registry', multiplier: 0.7};
      }
    } else {
      sim.plan.boost = {synottip: ['20900', '21900']};
      fixtures[22900] = fixtures[23900] = {active_arb_candidate: true};
    }
    sim.plan.overlap = {synottip: {stale: cold, fixtures}};
    const collector = new TiposCollector(sim.d);
    if (!cold) for (const [i, id] of sports.entries()) {
      // Vek posledného plného kola neprezrádza čas pokusu. Modelujeme aj tri neskoršie neúplné dávky.
      const duration = pages[i].length / rps, begin = last[i] - duration;
      const partial = i >= 6 && i < 9;
      collector.listAt.set(id, partial ? last[i] + 60 : begin);
      if (!partial) collector.f2Timing.set(id, {start: begin, pages: pages[i].length, duration,
        seen: new Set([900 + i * 1000])});
    }
    let recovered = null, filtered = 0;
    sim.d.upload = async row => {
      if (!row.url.endsWith('/GetWebStandardEvents')) return true;
      const meta = JSON.parse(row.body), i = meta.CategoryID - 200;
      if (meta.From) { if (!meta.Skip) filtered++; return; }
      if (meta.page !== pages[i].length - 1) return;
      // Pri studenom štarte prvé dve plné kolá ešte nemajú ACK z brány.
      if (!cold || full[i] >= 2) sim.plan.full_pass.synottip[meta.CategoryID] = String(meta.pass);
      if (full[i]) (i >= background ? hotGaps : gaps).push(row.captured_at - last[i]);
      else if (i >= background) firstHot.push(row.captured_at - start);
      full[i]++;
      last[i] = row.captured_at;
      if (recovered === null && full.every(Boolean)) recovered = sim.t - start;
    };
    collector.stopped = () => sim.calls.length + sim.boots.length >= grants;
    let nextVerify = 100;
    while (!collector.stopped()) {
      // Po siedmich obehoch (5 plných, 2 filtrované) pribudne signál pre polovicu katalógu.
      if (cold && collector.stat.requests >= 207) sim.plan.overlap.synottip.stale = false;
      if (collector.stat.requests >= nextVerify) {
        const at = start + nextVerify / rps;
        const result = await collector.verifyFixture({...item, fixture_id: '20900', deadline_at: at + 10, force_fresh: true});
        assert.ok(result.ok);
        verify.push(result.confirmed_at - at);
        nextVerify += 100;
      } else assert.ok(await collector.step());
    }
    const maxAge = Math.max(...last.map(t => sim.t - t)); // od štartu, ak ešte nebola prvá dávka
    const range = a => [Math.min(...a), Math.max(...a)];
    const waiting = sports.slice(0, background).map(id => sim.t - collector.listAt.get(id));
    console.log('SYNOTtip replay', {cold, grants: collector.stat.requests, recovered, maxAge, filtered,
      full: range(full.slice(0, background)), sinceAttempt: range(waiting),
      hotFull: range(full.slice(background)), firstHot: range(firstHot),
      maxGap: gaps.length ? Math.max(...gaps) : null, maxHotGap: Math.max(...hotGaps), verify: range(verify)});
    assert.equal(collector.stat.requests, grants);
    assert.equal(sim.calls.filter(c => c.ep === 'GetWebStandardCategories').length, cold ? 2 : 4);
    assert.equal(sim.maxBusy, 1);
    assert.equal(verify.length, Math.floor(grants / 100));
    assert.ok(Math.max(...verify) <= 3 / rps + 1e-6);
    assert.ok(recovered !== null && recovered < 300, 'všetkých 24 kategórií musí dostať nové plné kolo');
    assert.ok(filtered > 0, 'po obnove všetkých vzoriek a ACK má zostať priestor pre F2');
    assert.ok(maxAge < 300 && Math.max(...gaps, ...hotGaps) < 300, 'pri dostatočnej kapacite nesmie uplynúť TTL');
    assert.ok(Math.max(...waiting) < 300, 'každá splatná kategória musí dostať aj ďalší pokus');
    assert.ok(Math.min(...full.slice(background)) > Math.max(...full.slice(0, background)), 'priorita zostáva účinná');
  }

  // Tri lístky v jednom GET existovali pred capture. Druhý GET potrebuje nový dôkaz aj pri rovnakom zápase.
  const grouped = verifyWorld(det), results = [];
  grouped.d.api = async (path, opts) => {
    if (opts.method === 'GET') return {ok: true, text: async () => JSON.stringify({by_site: {synottip:
      [['111', '1'], ['111', 'over'], ['222', 'over']].map(([m, s], i) => ({
        ...item, request_id: 'ticket' + i, market_ids: [m], selection_ids: [s], force_fresh: i !== 0,
        deadline_at: grouped.t + 15}))}})};
    results.push(JSON.parse(opts.body).ok);
    return {ok: true};
  };
  const groupCollector = new TiposCollector(grouped.d);
  for (let i = 0; i < 2; i++) {
    await groupCollector.pollVerify();
    assert.equal(grouped.calls.length, i + 1);
  }
  assert.deepEqual(results, [true, false, true, true, false, true]);

  // Lístok dorazil počas prvej stránky; nečaká na poslednú. Všetky stránky sa odošlú.
  const paged = world(apiOnly((ep, b) => ({Result: 1, ReturnValue: b.EventID ? det : listPage(1, 4, {ids: [10 + b.Skip]})})),
    {cfg: {synottip_sports: [28], synottip_page_size: 1}});
  paged.d.site = SITES.synottip;
  const polls = [], replies = [];
  paged.d.api = async (path, opts) => {
    if (opts.method === 'POST') { replies.push(JSON.parse(opts.body)); return {ok: true}; }
    polls.push(paged.calls.filter(x => x.ep === 'GetWebStandardEvents').length);
    return {ok: true, text: async () => JSON.stringify({items: polls.length === 2 ?
      [{...item, site: 'synottip', deadline_at: paged.t + 10}] : []})};
  };
  const bulk = new TiposCollector(paged.d);
  await bulk.run(() => paged.sent.filter(x => x.url.endsWith('/GetWebStandardEvents')).length >= 4);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(polls.slice(0, 2), [0, 1]);
  assert.deepEqual(replies, [{request_id: item.request_id, ok: true}]);
  assert.deepEqual(paged.calls.filter(x => !x.body.EventID).map(x => x.body.Skip), [0, 1, 2, 3]);
  assert.ok(paged.calls.findIndex(x => x.body.EventID === 4321) < 3);
  // po termíne položky sa poller ani nesnaží
  vbody.by_site.synottip[0].deadline_at = wx6.t - 1; posted.length = 0;
  const skip = await cx6.verifyPoller.pollOnce();
  assert.equal(skip.handled, 0); assert.equal(posted.length, 0);
  // blokovaný zdroj: poller podľa zdieľanej zmluvy vôbec nepoluje; priame onVerify zlyhá bez požiadavky na stávkovku
  vbody.by_site.synottip[0].deadline_at = wx6.t + 30; posted.length = 0;
  cx6.blockedUntil = wx6.t + 60;
  const off = await cx6.verifyPoller.pollOnce();
  assert.deepEqual(off, {polled: false, handled: 0}, 'blokovaný zdroj: poller stojí'); assert.equal(posted.length, 0);
  const direct = await cx6.verifyFixture({fixture_id: '4321', deadline_at: wx6.t + 30});
  assert.equal(direct.ok, false); assert.equal(direct.status, 'source_unavailable');
  assert.equal(wx6.calls.filter(x => x.ep === 'GetWebStandardEventExt').length, 1, 'blokovaný zdroj nežiada');
  // bežná slučka: poller sa obslúži a výsledok dorazí
  const wx7 = verifyWorld(det), cx7 = new TiposCollector(wx7.d);
  const vbody2 = {at: wx7.t, by_site: {synottip: [{request_id: 'r10', fixture_id: '4321', deadline_at: wx7.t + 30}]}};
  const posted2 = [];
  cx7.d.api = async (path, opts) => {
    if (path === '/api/ingest-verify') return {ok: true, text: async () => JSON.stringify(vbody2)};
    posted2.push(JSON.parse(opts.body)); return {ok: true, text: async () => '{}'};
  };
  cx7.attachVerifyPoller();
  // priamo jedna obsluha pollera (v slučke run() by detail ešte čakal v regulátore, keď výsledok odpovedá)
  await cx7.verifyPoller.pollOnce();
  assert.equal(posted2.length, 1); assert.equal(posted2[0].request_id, 'r10');
  assert.ok(wx7.calls.some(x => x.ep === 'GetWebStandardEventExt' && x.body.EventID === 4321));
  // sieťový permit karty (networkPaced, dohoda s main.mjs): kolektor vlastné pace() nevolá – druhá verify
  // nečaká v regulátore; učenie z výsledkov (observe) a počítanie vlastných požiadaviek pokračuje
  const wxN = verifyWorld(det); wxN.d.networkPaced = true;
  const cxN = new TiposCollector(wxN.d);
  assert.equal(cxN.networkPaced, true, 'plánovač musí spustiť kolektor, ktorý odovzdáva pacing karte');
  await cxN.verifyFixture({fixture_id: '4321', deadline_at: wxN.t + 30});
  await cxN.verifyFixture({fixture_id: '4321', force_fresh: true, deadline_at: wxN.t + 30});
  const nc = wxN.calls.filter(x => x.ep === 'GetWebStandardEventExt');
  assert.equal(nc.length, 2);
  assert.ok(nc[1].t - nc[0].t < 1, 'pri sieťovom permite kolektor sám nepace-uje: ' + (nc[1].t - nc[0].t));
  assert.ok(cxN.stat.requests >= 2 && cxN.state().adaptive_rate.sample_count >= 2, 'záznam výsledkov pokračuje');
  // dve force_fresh verify po sebe držia odstup regulátora (fail-closed 1/s) a učenie z výsledkov pokračuje
  const wx8 = verifyWorld(det);
  const cx8 = new TiposCollector(wx8.d);
  await cx8.verifyFixture({fixture_id: '4321', deadline_at: wx8.t + 30});
  await cx8.verifyFixture({fixture_id: '4321', force_fresh: true, deadline_at: wx8.t + 30});
  const npCalls = wx8.calls.filter(x => x.ep === 'GetWebStandardEventExt');
  assert.ok(npCalls.length === 2 && npCalls[1].t - npCalls[0].t >= 0.5, 'vlastný pacing drží odstup aj pri verify: ' + (npCalls[1].t - npCalls[0].t));
  assert.ok(cx8.stat.requests >= 2, 'vlastné požiadavky sa počítajú pre oddelenie od pozadia');
  assert.ok(cx8.state().adaptive_rate.sample_count >= 2, 'učenie z výsledkov pokračuje');
}
// Regresia: skrátený/pretečený protobuf (NaN varint, chýbajúce bajty wire 0/1/2/5) sa musí odmietnuť, nie vrátiť 0.
{
  const overlong = Buffer.concat([Buffer.from([0x0a]), Buffer.alloc(160, 0x80), Buffer.from([0x01])]);
  assert.equal(eventCount(overlong), -1);
  assert.equal(pageEvents(overlong), -1);
  assert.equal(detailContents(overlong.toString('base64')), null);
  assert.equal(eventCount(Buffer.from([0x18, 0x80])), -1, 'skrátený varint poľa 3');
  assert.equal(eventCount(Buffer.from([0x0a, 0x64, 0x01])), -1, 'skrátený wire 2');
  assert.equal(eventCount(Buffer.from([0x0d, 0x01, 0x02])), -1, 'skrátený fixed32');
  assert.equal(pageEvents(Buffer.from([0x0d, 0x01, 0x02])), -1);
  assert.equal(eventCount(Buffer.from([0x09, 0x01, 0x02, 0x03])), -1, 'skrátený fixed64');
  assert.equal(pageEvents(Buffer.from([0x09, 0x01, 0x02, 0x03])), -1);
}
console.log('tipos: všetky testy prešli ✅');
