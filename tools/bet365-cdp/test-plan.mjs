// Testy pravidiel plánu (plan.mjs): bez čerstvého plánu brány sa nezbiera, zakázané stránky sa neotvárajú,
// odmietnutie prežije reštart a hlásenie blokácie sa doručí s potvrdením. Bez Chrome a bez siete (api je náhrada).
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {createPlanGate, createDenialStore, createMarkerPoster, createVerifyPoller, markerSite, receiverBlocks, planOff, gatewayPlan} from './plan.mjs';

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'bet365-plan-'));
const file = path.join(tmp, 'denied.json');

// 1) Brána bez plánu nič nepovolí; platný plán s prázdnym `disabled` povoľuje všetko.
{
  let t = 1000;
  const g = createPlanGate({now: () => t, ttl: 30, requirePlan: true});
  assert.equal(g.gateway(), true);
  assert.equal(g.ready(), false);
  assert.equal(g.off('bet365'), true);
  assert.equal(g.apply({at: t, disabled: []}), true);
  assert.equal(g.ready(), true);
  assert.equal(g.off('bet365'), false);
  // 2) Po 30 s je plán neplatný: zákaz platí pre všetko, kým nepríde nový (bez reštartu).
  t += 31;
  assert.equal(g.state().valid, false);
  assert.equal(g.ready(), false);
  for (const s of ['bet365', 'nike', 'tipsport', 'doxxbet', 'fortuna']) assert.equal(g.off(s), true, s);
  assert.equal(g.apply({at: t, disabled: []}), true);
  assert.equal(g.off('bet365'), false);
  // 3) Zakázaná stránka zo zoznamu, ostatné povolené.
  assert.equal(g.apply({at: t, disabled: ['bet365']}), true);
  assert.equal(g.off('bet365'), true);
  assert.equal(g.off('nike'), false);
  // Plán z budúcnosti alebo s nezmyselným časom = chyba (nič nepovolí).
  assert.equal(g.apply({at: t + 60, disabled: []}), false);
  assert.equal(g.apply({at: 0, disabled: []}), false);
  assert.equal(g.apply([1, 2], {}), false);
  assert.equal(g.state().error, 'odpoveď servera nie je plán');
}

// 1b) Platnosť sa ráta z času brány (`at`), nie z času prijatia: plán prijatý o 29 s platí už len sekundu.
// Odpoveď súbežnej požiadavky, ktorá nesie starší `at`, nesmie prepísať novší plán (zákaz by sa stratil).
{
  let t = 70000;
  const g = createPlanGate({now: () => t, ttl: 30, requirePlan: true});
  assert.equal(g.apply({at: t - 29, disabled: ['bet365']}), true);   // dorazil o 29 s, ale `at` je z brány
  assert.equal(g.ready(), true);
  t += 2;                                                            // 31 s od `at` = plán vypršal, aj keď sme ho prijali práve teraz
  assert.equal(g.state().valid, false);
  assert.equal(g.off('bet365'), true);
  assert.equal(g.apply({at: t, disabled: ['nike']}), true);
  assert.equal(g.off('nike'), true);
  assert.equal(g.apply({at: t - 5, disabled: []}), false, 'staršia odpoveď sa neprijme');
  assert.equal(g.off('nike'), true, 'novší plán platí ďalej');
  assert.equal(g.apply({at: t, disabled: []}), true, 'rovnaký čas = novšia odpoveď tej istej sekundy');
  assert.equal(g.off('nike'), false);
}

// 4) Brána, ktorá po prvku s `disabled` pošle plán bez neho, je chybná – starý zoznam platí naďalej (fail closed).
{
  let t = 5000;
  const g = createPlanGate({now: () => t, ttl: 30});
  assert.equal(g.gateway(), false);
  assert.equal(g.apply({at: t, disabled: ['bet365']}), true);      // prvý plán s `disabled` bránu odhalí
  assert.equal(g.gateway(), true);
  assert.equal(g.apply({at: t, wanted: {}}), false);
  assert.match(g.state().error, /disabled/);
  assert.equal(g.off('bet365'), true);
}

// 5) Starý panel (plán bez `disabled`) sa správa presne ako doteraz: nič nezakazuje a nikdy nečaká.
{
  let t = 9000;
  const g = createPlanGate({now: () => t, ttl: 30});
  assert.equal(g.apply({at: t, wanted: {nike: [1]}}), true);
  assert.equal(g.gateway(), false);
  assert.equal(g.ready(), true);
  for (const s of ['bet365', 'nike', 'chance']) assert.equal(g.off(s), false, s);
  t += 3600;                                                       // aj hodinu starý panelový plán je v poriadku
  assert.equal(g.ready(), true);
  assert.equal(g.off('bet365'), false);
  assert.equal(planOff({wanted: {}}, 'bet365'), false);
  assert.equal(gatewayPlan({wanted: {}}), false);
  assert.equal(gatewayPlan({at: 1, disabled: []}), true);
}

// 6) Miestny zákaz prežije reštart a ruší ho len brána, ktorá jeho hlásenie naozaj prevzala.
{
  let t = 20000;
  const a = createDenialStore({file, now: () => t});
  a.ban('bet365', 'challenge');
  assert.equal(a.has('bet365'), true);
  const b = createDenialStore({file, now: () => t});               // nová inštancia = reštart programu
  assert.equal(b.has('bet365'), true);
  assert.deepEqual(b.settle(t + 60), []);                          // neprevzaté hlásenie: zákaz ostáva aj po novom pláne
  assert.equal(b.has('bet365'), true);
  // Plán postavený pred prevzatím hlásenia o zakázanej stránke nič nehovorí – zákaz drží (inak by preteky s plánom
  // zrušili zákaz skôr, než ho brána vôbec uvidela).
  b.confirm('bet365');
  assert.deepEqual(b.settle(t - 1), []);
  assert.equal(b.has('bet365'), true);
  assert.deepEqual(b.settle(t + 1), ['bet365']);                    // brána zákaz po prevzatí vedie
  assert.equal(b.has('bet365'), false);
  // Hlásenie, ktoré brána neprevzala, sa po reštarte pošle znova – aj s `via` (Chance), inak by brána zakázala celý Tipsport.
  b.ban('chance', '403', 'https://www.tipsport.sk/__surebet_blocked', 'chance');
  assert.deepEqual(b.unsent().map(x => [x.site, x.status, x.url, x.via]), [['chance', '403', 'https://www.tipsport.sk/__surebet_blocked', 'chance']]);
  b.confirm('chance');
  assert.deepEqual(b.unsent(), []);
  b.settle(t + 1);
  // Aj keď brána stránku vedie v `disabled`, nepotvrdený zákaz sa neruší: hlásenie mohlo ostať nedoručené.
  b.ban('nike', '403', 'https://www.nike.sk/__surebet_blocked', null, 17);
  const replay = createDenialStore({file, now: () => t}).unsent();
  assert.equal(replay.find(x => x.site === 'nike').generation, 17, 'po reštarte ostáva zákaz viazaný na pôvodnú kartu');
  assert.deepEqual(b.settle(t + 100), []);
  assert.equal(b.has('nike'), true);
  assert.equal(createDenialStore({file, now: () => t}).has('bet365'), false);
  // Poškodený súbor nesmie zhodiť program ani ticho povoliť stránku: zákazy zo súboru sa proste nečítajú.
  fs.writeFileSync(file, '{to nie je json');
  const c = createDenialStore({file, now: () => t});
  assert.equal(c.has('bet365'), false);
  assert.equal(c.has('nike'), false);
  c.ban('nike', '403');
  assert.equal(JSON.parse(fs.readFileSync(file, 'utf8')).nike.status, '403');
}

// 7) Hlásenie blokácie: doručí sa ako samostatná položka a opakuje sa, kým ho brána neprijme.
{
  const sent = [];
  let t = 30000, fail = 0;
  const answers = [
    {ok: true, status: 200, text: async () => JSON.stringify({ok: true, accepted: 0, rejected: {}})},        // ešte nič
    {ok: false, status: 413, text: async () => ''},                                                          // príliš veľká dávka
    {ok: true, status: 200, text: async () => JSON.stringify({ok: true, accepted: 1, rejected: {}})},        // prijaté
  ];
  const p = createMarkerPoster({api: async (url, opt) => { sent.push([url, JSON.parse(opt.body)]); assert.equal(JSON.parse(opt.body).items.length, 1); return answers[Math.min(fail++, answers.length - 1)]; },
    now: () => t, say: () => {}, sleep: async ms => { t += ms / 1000; }});
  await p.post({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});
  assert.equal(p.pending(), 0);
  assert.equal(sent.length, 3, 'neúspešné odpovede sa opakujú');
  assert.equal(sent[0][0], '/api/ingest');
}

// 8) Brána, ktorá položku odmietla natrvalo (bad_url), sa neopakuje donekonečna a ohlási sa to.
{
  const said = [];
  let t = 40000, calls = 0;
  const p = createMarkerPoster({api: async () => { calls++; return {ok: true, status: 200, text: async () => JSON.stringify({ok: true, accepted: 0, rejected: {bad_url: 1}})}; },
    now: () => t, say: m => said.push(m), sleep: async ms => { t += ms / 1000; }});
  await p.post({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});
  assert.equal(calls, 1);
  assert.equal(p.pending(), 0);
  assert.equal(said.length, 1);
  // `site_disabled` = zákaz už platí, položka je vybavená.
  const q = createMarkerPoster({api: async () => ({ok: true, status: 200, text: async () => JSON.stringify({ok: true, accepted: 0, rejected: {site_disabled: 1}})}),
    now: () => t, say: () => {}, sleep: async ms => { t += ms / 1000; }});
  await q.post({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});
  assert.equal(q.pending(), 0);
}

// 9) Pri ukončení programu sa čakajúce hlásenie ešte skúsi doručiť (inak ho reštart stratí).
{
  let t = 50000, up = false;
  const p = createMarkerPoster({api: async () => (up ? {ok: true, status: 200, text: async () => JSON.stringify({ok: true, accepted: 1, rejected: {}})}
    : {ok: false, status: 503, text: async () => ''}),
    now: () => t, say: () => {}, sleep: async ms => { t += ms / 1000; up = t > 50005; }});
  p.post({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});
  await p.flush(20);
  assert.equal(p.pending(), 0, 'hlásenie sa počas ukončenia doručilo');
}

// 10) Blokácie z receivera /status: len nové `blocked` karty, staré/ukončené inak sa nehlasia.
{
  const st = {views: [{tab: 1, state: 'connected'}], finished: [{tab: 1, state: 'blocked', age: 5}, {tab: 2, state: 'stop', age: 5}, {tab: 3, state: 'blocked', age: 2}]};
  assert.deepEqual(receiverBlocks(st, 100, {}), [{tab: '1', at: 95}, {tab: '3', at: 98}]);
  assert.deepEqual(receiverBlocks(st, 100, {'1': 95, '3': 98}), []);
  // Receiver posiela vek od konca zberu, takže `now - age` je čas blokácie a s časom sa nemení (inak by sa tá istá
  // blokácia hlásila znova pri každej obnove stránky /status).
  assert.deepEqual(receiverBlocks({finished: [{tab: 1, state: 'blocked', age: 35}, {tab: 3, state: 'blocked', age: 32}]}, 130, {'1': 95, '3': 98}), []);
  assert.deepEqual(receiverBlocks({finished: [{tab: 1, state: 'blocked', age: 35}]}, 130, {'1': 95}), []);
  assert.deepEqual(receiverBlocks(null, 100, {}), []);
  assert.deepEqual(receiverBlocks({finished: [{tab: null, state: 'blocked', age: 1}]}, 100, {}), []);
}

// 11) Hlásenie patrí stránke: `via` (pomocný kanál Chance) má prednosť pred hostiteľom.
{
  assert.equal(markerSite('https://www.bet365.com/__surebet_blocked'), 'bet365');
  assert.equal(markerSite('https://www.365365104.com/__surebet_blocked'), 'bet365');
  assert.equal(markerSite('https://www.tipsport.sk/__surebet_blocked', 'chance'), 'chance');
  assert.equal(markerSite('https://www.ifortuna.sk/__surebet_blocked'), 'fortuna');
  assert.equal(markerSite('https://www.etipos.sk/__surebet_blocked'), 'tipos');
  assert.equal(markerSite('https://example.test/__surebet_blocked'), null);
  assert.equal(markerSite('nie je adresa'), null);
}

// 12) Po výpadku brány (hlásenie ostalo vo fronte) obnovené spojenie doručenie znovu spustí (`kick`) – inak by
// hlásenie čakalo do ďalšieho hlásenia alebo ukončenia a fronta by sa nikdy nevyprázdnila.
{
  let t = 60000, up = false, calls = 0;
  const p = createMarkerPoster({api: async (url, opt) => { calls++; return up
      ? {ok: true, status: 200, text: async () => JSON.stringify({ok: true, accepted: 1, rejected: {}})}
      : {ok: false, status: 503, text: async () => ''}; },
    now: () => t, say: () => {}, hold: 5, sleep: async ms => { t += ms / 1000; }});
  await p.post({url: 'https://www.tipsport.sk/__surebet_blocked', body: null, data: {status: '429'}, via: 'chance'});
  assert.equal(p.pending(), 1, 'nedostupná brána: hlásenie ostáva vo fronte');
  assert.ok(t - 60000 <= 5, 'čakanie na doručenie je ohraničené `hold` (' + (t - 60000) + ' s)');
  const tried = calls;
  up = true;
  await p.kick();
  assert.equal(p.pending(), 0, 'obnovené spojenie hlásenie doručí');
  assert.ok(calls > tried);
  // Hlásenie pomocného kanála musí ostať s `via`: bez neho by brána zakázala celý Tipsport namiesto kanála Chance.
  let via = null;
  const q = createMarkerPoster({api: async (url, opt) => { via = JSON.parse(opt.body).items[0].via; return {ok: true, status: 200, text: async () => JSON.stringify({ok: true, accepted: 1, rejected: {}})}; },
    now: () => t, say: () => {}});
  await q.post({url: 'https://www.tipsport.sk/__surebet_blocked', body: null, data: {status: '429'}, via: 'chance'});
  assert.equal(via, 'chance');
}

// 13) Ukončenie programu nesmie čakať na nedostupnú bránu: `flush(sec)` skončí do `sec` sekúnd, zvyšok fronty ostane.
{
  let t = 70000;
  const p = createMarkerPoster({api: async () => ({ok: false, status: 503, text: async () => ''}),
    now: () => t, say: () => {}, sleep: async ms => { t += ms / 1000; }});
  p.post({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});
  await p.flush(5);
  assert.ok(t - 70000 <= 5, 'flush(5) čaká najviac 5 s aj pri `hold` 120 s (' + (t - 70000) + ' s)');
  assert.equal(p.pending(), 1, 'nedoručené hlásenie ostáva vo fronte pre ďalší pokus');
}

// 14) Tvrdý koniec ukončenia programu: `flush` nastaví čas, ktorý už `kick`/`post` nesmie predĺžiť. Inak by každý
// úspešný plán (main.mjs volá `POSTER.kick()` pri každom GET) posunul koniec o `hold` a proces by čakal na SIGKILL.
{
  let t = 80000;
  const p = createMarkerPoster({api: async () => ({ok: false, status: 503, text: async () => ''}),
    now: () => t, say: () => {}, hold: 120, sleep: async ms => { t += ms / 1000; }});
  p.post({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});
  const done = p.flush(5);
  await p.kick();         // brána medzitým odpovedala na plán (main.mjs) – ukončenie to nesmie naťahovať
  await p.post({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});
  await done;
  assert.ok(t - 80000 <= 5, 'ukončenie sa nesmie predĺžiť kick/post (' + (t - 80000) + ' s)');
  assert.equal(p.pending(), 2, 'nedoručené hlásenia ostávajú vo fronte pre ďalší štart');
}
// 15) Regresia: skok hodín dozadu musí zneplatniť budúci plán (fail closed) a prijať čerstvý plán s novým zákazom.
{
  let t = 90000;
  const g = createPlanGate({now: () => t, ttl: 30, requirePlan: true});
  assert.equal(g.apply({at: t, disabled: []}), true);
  assert.equal(g.off('nike'), false);
  t -= 60;
  assert.equal(g.valid(), false, 'budúci plán po skoku hodín dozadu nesmie ostať platný');
  assert.equal(g.off('nike'), true, 'fail closed po skoku hodín dozadu');
  assert.equal(g.apply({at: t, disabled: ['nike']}), true, 'čerstvý plán po skoku hodín dozadu sa musí prijať');
  assert.equal(g.off('nike'), true);
  assert.equal(g.off('stake'), false);
}
// 16) Regresia: poškodené položky v súbore denial store nesmú zhodiť unsent/confirm/settle; null položky vo verify pollere nesmú prerušiť slučku.
{
  const badDenial = path.join(tmp, 'corrupt-denied.json');
  fs.writeFileSync(badDenial, JSON.stringify({nike: null, stake: 'corrupt', tipsport: {status: '403', at: 1000}}));
  const ds = createDenialStore({file: badDenial, now: () => 1000});
  assert.ok(Array.isArray(ds.unsent()));
  assert.equal(ds.has('tipsport'), true);
  assert.equal(ds.has('stake'), true, 'poškodený záznam zákazu ostáva fail closed');
  ds.confirm('stake');
  assert.deepEqual(ds.settle(1005), ['stake']);

  let verified = 0;
  const poller = createVerifyPoller({
    site: 'nike', now: () => 1000,
    onVerify: async () => { verified++; return true; },
    api: async url => url === '/api/ingest-verify'
      ? {ok: true, text: async () => JSON.stringify({by_site: {nike: [null, 'bad', {request_id: 'r1', fixture_id: '1', deadline_at: 1010}]}})}
      : {ok: true, text: async () => '{"ok":true}'},
  });
  const res = await poller.pollOnce();
  assert.equal(res.handled, 1);
  assert.equal(verified, 1);
}
// 17) Regresia (R17b Stake P0): server-fenced item.generation nesmie spracovať poller bez generácie a HTTP 409 stale_generation nesmie spustiť opakovanú verify búrku.
{
  let callsMissing = 0;
  const unfenced = createVerifyPoller({
    site: 'stake', now: () => 1000,
    onVerify: async () => { callsMissing++; return true; },
    api: async url => url === '/api/ingest-verify'
      ? {ok: true, text: async () => JSON.stringify({by_site: {stake: [{request_id: 'r-fenced', generation: 5, fixture_id: '1', deadline_at: 1010}]}})}
      : {ok: false, status: 409, text: async () => '{"error":"stale_generation"}'},
  });
  const r0 = await unfenced.pollOnce();
  assert.equal(r0.handled, 0, 'poller bez generácie nesmie spustiť server-fenced lístok');
  assert.equal(callsMissing, 0);

  let calls409 = 0, t = 1000;
  const fenced = createVerifyPoller({
    site: 'stake', generation: 5, now: () => t,
    onVerify: async () => { calls409++; return true; },
    api: async url => url === '/api/ingest-verify'
      ? {ok: true, text: async () => JSON.stringify({by_site: {stake: [{request_id: 'r-409', generation: 5, fixture_id: '1', deadline_at: 1010}]}})}
      : {ok: false, status: 409, text: async () => '{"error":"stale_generation"}'},
  });
  assert.equal((await fenced.pollOnce()).handled, 1);
  assert.equal((await fenced.pollOnce()).handled, 0, 'po 409 stale_generation sa ten istý request_id nesmie opakovať');
  assert.equal((await fenced.pollOnce()).handled, 0);
  assert.equal(calls409, 1, 'žiadna 30x verify búrka po 409');
  // Po expirácii deadline sa rejected mapa uvoľní
  t = 1015;
  assert.equal((await fenced.pollOnce()).handled, 0);
}

fs.rmSync(tmp, {recursive: true, force: true});
console.log('test-plan.mjs: OK');
