// Testy transportného časovania CDP (transport-timing.mjs) bez siete a bez Chrome.
// Kaukálne rozloženie času požiadavky: lokálne čakanie (budget + chrome slot) verzus skutočný transport
// (dispatch -> hlavičky odpovede, bez tela a parsovania). Čísla v testoch kopírują sondážne hodnoty
// z probe-transport-timing.mjs (localhost, headless Chrome): timing.requestTime sa razítkuje pri
// pokračovaní interceptu, wallTime - timestamp je konverzia monotonickej stopy na wall clock,
// položky dns/connect sú -1 pri znovupoužitom spojení a kladné pri novom.
import assert from 'node:assert/strict';
import {TransportTimer, wireTransportTiming} from './transport-timing.mjs';
import {AdaptiveRate} from './adaptive-rate.mjs';
import {NikeCollector} from './nike.mjs';
import {StakeCollector, Q_DETAIL} from './stake.mjs';

// Jednotková stopa: wallTime a timestamp sú konzistentné (sonda: obe číselne v sekundách tej istej
// monotonickej hodiny; requestTime zdieľa základ, ostatné polia timing sú ms relatívne k nemu).
function mk(over = {}) {
  const base = {wallTime: 1796643300.0, timestamp: 733900.0, requestTime: 733900.4};
  return {...base, ...over};
}
const ev = {
  request(id, url, t, opts = {}) {
    return {requestId: id, frameId: 'F', loaderId: 'L', type: 'XHR', initiator: {type: 'script'},
      request: {url, method: opts.method || 'GET', headers: {}}, timestamp: t.timestamp, wallTime: t.wallTime,
      ...(opts.redirectResponse ? {redirectResponse: opts.redirectResponse} : {})};
  },
  response(id, url, t, timing, opts = {}) {
    return {requestId: id, frameId: 'F', loaderId: 'L', type: 'XHR', timestamp: t.timestamp + 0.5,
      response: {url, status: opts.status ?? 200, headers: {}, timing,
        fromDiskCache: !!opts.fromDiskCache, fromServiceWorker: !!opts.fromServiceWorker}};
  },
  timing(parts) {
    return {requestTime: parts.requestTime, proxyStart: -1, proxyEnd: -1, dnsStart: -1, dnsEnd: -1,
      connectStart: -1, connectEnd: -1, sslStart: -1, sslEnd: -1, workerStart: -1, workerReady: -1,
      workerFetchStart: -1, workerRespondWithSettled: -1, sendStart: -1, sendEnd: -1, pushStart: 0, pushEnd: 0,
      receiveHeadersStart: -1, receiveHeadersEnd: -1, ...parts};
  },
};
// Falošná CDP relácia: zaregistruje handlery a nechá test ich riadené volať.
function fakeSession() {
  const handlers = new Map();
  return {
    closed: false,
    on(method, fn) { const a = handlers.get(method); if (a) a.push(fn); else handlers.set(method, [fn]); },
    emit(method, params, sid = null) { for (const fn of handlers.get(method) || []) fn(params, sid); },
  };
}
function timer() {
  const s = fakeSession();
  const out = [];
  const tt = new TransportTimer();
  tt.onMeasurement = (queueWaitMs, requestLatencyMs) => out.push({queueWaitMs, requestLatencyMs});
  tt.attach(s);
  return {s, tt, out};
}

// --- 1. Znovupoužité spojenie: dispatch je sendStart; latencia je len serverová cesta hlavičiek,
//        queueWait = rozpočtové čakanie (pauza interceptu) + slot wait medzi requestTime a sendStart.
{
  const {s, out} = timer();
  const t = mk();                    // requestTime je 400 ms po timestamp: pauza interceptu (budget wait)
  s.emit('Network.requestWillBeSent', ev.request('r1', 'https://x/api', t));
  const timing = ev.timing({requestTime: t.requestTime, sendStart: 120, sendEnd: 140, receiveHeadersStart: 900, receiveHeadersEnd: 950});
  s.emit('Network.responseReceived', ev.response('r1', 'https://x/api', t, timing));
  assert.equal(out.length, 1, 'jedna meraná odpoveď');
  const m = out[0];
  // queueWait = (requestTime - timestamp)*1000 + sendStart = 400 + 120 – všetko z jednej monotonickej
  // stopy: budget wait (pauza interceptu do requestTime) + chrome slot wait, bez wall hodín automatu.
  assert.ok(Math.abs(m.queueWaitMs - 520) < 1e-6, 'queueWait = pauza + slot wait z monotonickej stopy');
  assert.ok(Math.abs(m.requestLatencyMs - (950 - 120)) < 1e-6, 'latencia = receiveHeadersEnd - sendStart pri znovupoužitom spojení');
}

// --- 2. Nové spojenie: dispatch začína najskoršou kladnou známkou (dnsStart < connectStart < sendStart);
//        zriadenie spojenia patrí do latencie transportu, nie do čakania.
{
  const {s, out} = timer();
  const t = mk();
  s.emit('Network.requestWillBeSent', ev.request('r2', 'https://x/api', t));
  const timing = ev.timing({requestTime: t.requestTime, dnsStart: 100, dnsEnd: 200, connectStart: 200, connectEnd: 350,
    sslStart: 210, sslEnd: 350, sendStart: 360, sendEnd: 380, receiveHeadersStart: 900, receiveHeadersEnd: 960});
  s.emit('Network.responseReceived', ev.response('r2', 'https://x/api', t, timing));
  assert.equal(out.length, 1);
  const m = out[0];
  assert.ok(Math.abs(m.requestLatencyMs - (960 - 100)) < 1e-6, 'latencia zahŕňa dns+connect+ssl+send+server');
  assert.ok(Math.abs(m.queueWaitMs - 500) < 1e-6, 'queueWait končí pri dnsStart (400 + 100)');
}

// --- 3. Proxy vetva: proxyStart je najskoršia známa známka zriadenia.
{
  const {s, out} = timer();
  const t = mk();
  s.emit('Network.requestWillBeSent', ev.request('r3', 'https://x/api', t));
  const timing = ev.timing({requestTime: t.requestTime, proxyStart: 30, proxyEnd: 80, connectStart: 80, connectEnd: 200,
    sendStart: 210, receiveHeadersEnd: 700});
  s.emit('Network.responseReceived', ev.response('r3', 'https://x/api', t, timing));
  assert.equal(out.length, 1);
  assert.ok(Math.abs(out[0].requestLatencyMs - (700 - 30)) < 1e-6, 'dispatch od proxyStart');
  assert.ok(Math.abs(out[0].queueWaitMs - 430) < 1e-6, 'queueWait = 400 + proxyStart 30');
}

// --- 4. Požiadavka bez pauzy interceptu: queueWait je merateľný rovnako – celý výpočet je z jednej
//        monotonickej stopy (requestTime vs timestamp), žiadne wall hodiny automatu sa nepotrebujú.
{
  const {s, out} = timer();
  const t = mk();
  s.emit('Network.requestWillBeSent', ev.request('r4', 'https://x/api', t));
  const timing = ev.timing({requestTime: t.requestTime, sendStart: 50, receiveHeadersEnd: 300});
  s.emit('Network.responseReceived', ev.response('r4', 'https://x/api', t, timing));
  assert.equal(out.length, 1);
  assert.ok(Math.abs(out[0].queueWaitMs - 450) < 1e-6, 'queueWait = 400 + sendStart 50 aj bez pauzy');
  assert.ok(Math.abs(out[0].requestLatencyMs - 250) < 1e-6);
}

// --- 5. Súbežné požiadavky s obráteným poradím odpovedí: každá meraná podľa vlastného requestId.
{
  const {s, out} = timer();
  const ta = mk(), tb = mk({wallTime: 1796643300.01, timestamp: 733900.01, requestTime: 733900.3});
  s.emit('Network.requestWillBeSent', ev.request('a', 'https://x/api/a', ta));
  s.emit('Network.requestWillBeSent', ev.request('b', 'https://x/api/b', tb));
  // b odpovie skôr než a
  s.emit('Network.responseReceived', ev.response('b', 'https://x/api/b', tb, ev.timing({requestTime: tb.requestTime, sendStart: 80, receiveHeadersEnd: 200})));
  s.emit('Network.responseReceived', ev.response('a', 'https://x/api/a', ta, ev.timing({requestTime: ta.requestTime, sendStart: 150, receiveHeadersEnd: 700})));
  assert.equal(out.length, 2);
  const [mb, ma] = out;
  assert.ok(Math.abs(mb.requestLatencyMs - 120) < 1e-6 && Math.abs(ma.requestLatencyMs - 550) < 1e-6, 'latencie sa nepomiešajú');
  // queueWait a: (requestTime - timestamp)*1000 + sendStart = 400 + 150; b: 290 + 80 – každá z vlastnej stopy
  assert.ok(Math.abs(ma.queueWaitMs - 550) < 1e-6, 'queueWait a = pauza + slot z vlastnej monotonickej stopy');
  assert.ok(Math.abs(mb.queueWaitMs - 370) < 1e-6, 'queueWait b = z vlastnej monotonickej stopy');
}

// --- 6. Vylúčenia: presmerovaný reťazec, cache, worker, chýbajúce timing, ne-2xx, cudzie typy a child relácie.
{
  const {s, out} = timer();
  const t = mk();
  // redirect reťazec: druhý requestWillBeSent nesie redirectResponse pod tým istým requestId
  s.emit('Network.requestWillBeSent', ev.request('red', 'https://x/r', t));
  s.emit('Network.requestWillBeSent', ev.request('red', 'https://x/after', mk({wallTime: 1796643300.5, timestamp: 733900.5, requestTime: 733900.6}),
    {redirectResponse: {status: 302, headers: {}}}));
  s.emit('Network.responseReceived', ev.response('red', 'https://x/after', t, ev.timing({requestTime: 733900.6, sendStart: 50, receiveHeadersEnd: 200})));
  // cache zásahy
  s.emit('Network.requestWillBeSent', ev.request('c1', 'https://x/c', t));
  s.emit('Network.responseReceived', ev.response('c1', 'https://x/c', t, ev.timing({requestTime: t.requestTime, sendStart: 10, receiveHeadersEnd: 20}), {fromDiskCache: true}));
  s.emit('Network.requestWillBeSent', ev.request('c2', 'https://x/c', t));
  s.emit('Network.responseReceived', ev.response('c2', 'https://x/c', t, ev.timing({requestTime: t.requestTime, sendStart: 10, receiveHeadersEnd: 20}), {fromServiceWorker: true}));
  // worker zásah v timing
  s.emit('Network.requestWillBeSent', ev.request('c3', 'https://x/c', t));
  s.emit('Network.responseReceived', ev.response('c3', 'https://x/c', t, ev.timing({requestTime: t.requestTime, workerStart: 1, sendStart: 10, receiveHeadersEnd: 20})));
  // chýbajúci timing
  s.emit('Network.requestWillBeSent', ev.request('c4', 'https://x/c', t));
  s.emit('Network.responseReceived', ev.response('c4', 'https://x/c', t, null));
  // ne-2xx
  s.emit('Network.requestWillBeSent', ev.request('c5', 'https://x/c', t));
  s.emit('Network.responseReceived', ev.response('c5', 'https://x/c', t, ev.timing({requestTime: t.requestTime, sendStart: 10, receiveHeadersEnd: 20}), {status: 500}));
  // dokument sa vôbec nesleduje
  s.emit('Network.requestWillBeSent', {...ev.request('doc', 'https://x/', t), type: 'Document'});
  // child relácia (rámec/worker) sa ignoruje
  s.emit('Network.requestWillBeSent', ev.request('child', 'https://x/api', t), 'child-session-1');
  assert.equal(out.length, 0, 'žiadne meranie z redirect/cache/worker/ne-2xx/chýbajúceho timingu');
  assert.equal(out.filter(m => m.url === 'https://x/').length, 0);
}

// --- 7. loadingFailed zametá záznam: zamietnutá/chybná požiadavka sa nemeria a nezleje.
{
  const {s, tt, out} = timer();
  const t = mk();
  s.emit('Network.requestWillBeSent', ev.request('f1', 'https://x/api', t));
  s.emit('Network.loadingFailed', {requestId: 'f1', timestamp: t.timestamp + 0.2, errorText: 'net::ERR_ABORTED'});
  assert.equal(out.length, 0, 'zamietnutá požiadavka (failRequest) sa nemeria');
  assert.equal(tt.pendingCount(), 0, 'záznam sa zamaže');
}

// --- 8. Ohraničenie pamäte: povodeň nedokončených požiadaviek nepresiahne strop.
{
  const {s, tt} = timer();
  const t = mk();
  for (let i = 0; i < 600; i++) s.emit('Network.requestWillBeSent', ev.request('x' + i, 'https://x/api?i=' + i, t));
  assert.ok(tt.pendingCount() <= 512, 'počet sledovaných požiadaviek je ohraničený');
}

// --- 9. Odolnosť voči pokazeným udalostiam CDP: nič nehádže, nič sa nevymyslí.
{
  const {s, out} = timer();
  assert.doesNotThrow(() => {
    s.emit('Network.requestWillBeSent', null);
    s.emit('Network.requestWillBeSent', {requestId: 'z'});
    s.emit('Network.responseReceived', null);
    s.emit('Network.responseReceived', {requestId: 'z', response: null});
    s.emit('Network.loadingFailed', null);
    s.emit('Network.loadingFinished', null);
  });
  assert.equal(out.length, 0);
  // nekonzistentné timing (headers pred dispatch) sa nezmeria
  const t = mk();
  s.emit('Network.requestWillBeSent', ev.request('bad', 'https://x/api', t));
  s.emit('Network.responseReceived', ev.response('bad', 'https://x/api', t, ev.timing({requestTime: t.requestTime, sendStart: 500, receiveHeadersEnd: 100})));
  assert.equal(out.length, 0, 'nekonzistentné časovanie = neznáme, nie vymyslené');
}

// --- 10. wireTransportTiming: v networkPaced epizóde sa VŽDY vojde do meracieho režimu (wall fallback
//         vypnutý), aj keby sa tracker nepodarilo pripojiť – potom len neprídu vzorky. Meranie ide
//         do AdaptiveRate raz za odpoveď a worker RTT kŕmi pozorovateľ priamo, raz za meranie.
{
  const rateD = {now: () => 1000, sleep: async () => {}, cfg: {}, load: () => ({}), save: () => {}};
  const rate = new AdaptiveRate(rateD, 'wire', 1, 1, 10);
  const rtts = [];
  const col = {adaptive: rate, recordRtt: sec => rtts.push(sec)};
  const s = fakeSession();
  const tt = wireTransportTiming({session: s, col});
  assert.ok(tt, 'zapojenie vzniklo');
  assert.equal(rate.transportTimed, true, 'useTransportTiming zapnuté vždy (networkPaced epizóda)');
  // Meraná odpoveď: záznam do rate.recordTransportTiming (latencia aj queue wait histogramy)
  // a zároveň jedno nakŕmenie worker RTT transportnou latenciou (v sekundách).
  const t = mk();
  s.emit('Network.requestWillBeSent', ev.request('w1', 'https://x/api', t));
  s.emit('Network.responseReceived', ev.response('w1', 'https://x/api', t, ev.timing({requestTime: t.requestTime, sendStart: 100, receiveHeadersEnd: 400})));
  assert.equal(rate.timed, 1, 'jedna meraná odpoveď = jedna vzorka latencie');
  assert.equal(rate.waitCount, 1, 'jedna vzorka queue wait');
  assert.deepEqual(rtts, [0.3], 'worker RTT dostane transportnú latenciu (300 ms) raz za meranie');
  // Wall-clock fallback je vypnutý: observe(ok) bez transportu nepridáva do hist latencie.
  rate.observe(999, 'ok', 'refresh', false);
  assert.equal(rate.timed, 1, 'observe(ok) nepridáva wall vzorku v transportnom režime');
  // Kolektor bez recordRtt (tipos/tipsport) sa zapojí tiež – RTT kŕmenie sa len preskočí.
  const col2 = {limiter: new AdaptiveRate({now: () => 1, sleep: async () => {}, cfg: {}, load: () => ({}), save: () => {}}, 'wire2', 1, 1, 10)};
  assert.ok(wireTransportTiming({session: fakeSession(), col: col2}), 'limiter kolektor sa zapojí rovnako');
  assert.equal(col2.limiter.transportTimed, true);
  // Bez regulátora nie je čo zapojiť.
  assert.equal(wireTransportTiming({session: fakeSession(), col: {}}), null);
  // Bez session (CDP sa nepodarilo): merací režim aj tak – žiadny wall fallback, len 0 vzoriek.
  const rate3 = new AdaptiveRate({now: () => 1, sleep: async () => {}, cfg: {}, load: () => ({}), save: () => {}}, 'wire3', 1, 1, 10);
  const col3 = {adaptive: rate3};
  assert.equal(wireTransportTiming({session: null, col: col3}), null, 'bez relácie tracker nevznikne');
  assert.equal(rate3.transportTimed, true, 'aj tak merací režim: žiadny wall fallback v networkPaced epizóde');
}

// --- 11. RTT kŕmenie je raz za meranie, žiadne znovupoužitie vzorky pre súbežné dokončenia:
//         dve súbežné požiadavky = dve nezávislé kŕmenia vlastnými latenciami; odpoveď bez merania
//         (vylúčená) nekŕmi vôbec. Poradie dokončení kolektora na to nemá vplyv (nekonzultuje transport).
{
  const rate = new AdaptiveRate({now: () => 1000, sleep: async () => {}, cfg: {}, load: () => ({}), save: () => {}}, 'conc', 1, 1, 10);
  const rtts = [];
  const col = {adaptive: rate, recordRtt: sec => rtts.push(sec)};
  const s = fakeSession();
  wireTransportTiming({session: s, col});
  const ta = mk(), tb = mk({wallTime: 1796643300.01, timestamp: 733900.01, requestTime: 733900.3});
  s.emit('Network.requestWillBeSent', ev.request('ca', 'https://x/api', ta));
  s.emit('Network.requestWillBeSent', ev.request('cb', 'https://x/api', tb));
  // odpovede v obrátenom poradí, každá nesie vlastnú latenciu
  s.emit('Network.responseReceived', ev.response('cb', 'https://x/api', tb, ev.timing({requestTime: tb.requestTime, sendStart: 100, receiveHeadersEnd: 500})));
  s.emit('Network.responseReceived', ev.response('ca', 'https://x/api', ta, ev.timing({requestTime: ta.requestTime, sendStart: 100, receiveHeadersEnd: 250})));
  assert.deepEqual(rtts, [0.4, 0.15], 'dve merania = dve kŕmenia vlastnými latenciami (žiadne zdieľanie vzorky)');
  // vylúčená odpoveď (cache) nekŕmi
  s.emit('Network.requestWillBeSent', ev.request('cc', 'https://x/api', ta));
  s.emit('Network.responseReceived', ev.response('cc', 'https://x/api', ta, ev.timing({requestTime: ta.requestTime, sendStart: 5, receiveHeadersEnd: 10}), {fromDiskCache: true}));
  assert.equal(rtts.length, 2, 'vylúčená odpoveď nekŕmi RTT');
}

// --- 12. Revalidácia (verify): cielená požiadavka prechádza tou istou cestou a meria sa rovnako;
//         zamietnutie permitom (deny handling) sa nemeria vôbec.
{
  const rateD = {now: () => 1000, sleep: async () => {}, cfg: {}, load: () => ({}), save: () => {}};
  const rate = new AdaptiveRate(rateD, 'vrf', 1, 1, 10);
  const s = fakeSession();
  wireTransportTiming({session: s, col: {adaptive: rate}});
  const t = mk();
  // verify POST (stake graphql) – meria sa
  s.emit('Network.requestWillBeSent', ev.request('v1', 'https://x/_api/v1/graphql', t, {method: 'POST'}));
  s.emit('Network.responseReceived', ev.response('v1', 'https://x/_api/v1/graphql', t, ev.timing({requestTime: t.requestTime, sendStart: 90, receiveHeadersEnd: 300})));
  // zamietnutá požiadavka: pauza -> loadingFailed (permit deny / failRequest), žiadna odpoveď
  s.emit('Network.requestWillBeSent', ev.request('v2', 'https://x/_api/v1/graphql', t, {method: 'POST'}));
  s.emit('Network.loadingFailed', {requestId: 'v2', timestamp: t.timestamp + 1, errorText: 'net::ERR_ABORTED'});
  assert.equal(rate.timed, 1, 'verify odpoveď sa zmeria raz; zamietnutá nikdy');
}

// --- 13. Kolektory v networkPaced (CDP) režime NEKŔMIA RTT wall-clockom: queue wait sa nikdy
//         nemieša do Littleho zákona. Legacy režim (bez networkPaced) si wall necháva.
{
  const w = {t: 5000, sent: []};
  const d = {
    now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); },
    plan: () => ({at: w.t}), say: () => {}, cfg: {stake_sports: ['soccer']}, load: () => ({}), save: () => {},
    networkPaced: true,
    evalAsync: async () => { w.t += 8.0; return JSON.stringify({s: 200, t: JSON.stringify({data: {slugFixture: {id: 1}}})}); },
  };
  const c = new StakeCollector(d);
  const before = c.ewmaRtt;
  await c.gql(Q_DETAIL, {f: 'a-b'}, 'refresh');
  assert.equal(c.ewmaRtt, before, 'stake gql v CDP režime nemieša 8 s queue wait do RTT');
}
{
  const w = {t: 1000, sent: []};
  const detail = {sportEvents: [], markets: [], bets: []};
  const d = {
    now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async item => { w.sent.push(item); },
    plan: () => ({at: w.t, wanted: {nike: []}}), say: () => {}, cfg: {nike_rps: 5}, load: () => ({}), save: () => {},
    networkPaced: true,
    evalAsync: async () => { w.t += 6.0; return JSON.stringify({s: 200, t: JSON.stringify(detail)}); },
  };
  const c = new NikeCollector(d);
  const before = c.ewmaRtt;
  await c.get(c.detailPath('ev1'));
  assert.equal(c.ewmaRtt, before, 'nike detail v CDP režime nemieša 6 s queue wait do RTT');
  assert.equal(c.rttSamples.length, 0, 'žiadna wall vzorka v telemetrii');
}
{
  const w = {t: 5000, sent: []};
  const d = {
    now: () => w.t, sleep: async ms => { w.t += ms / 1000; }, upload: async () => {},
    plan: () => ({at: w.t}), say: () => {}, cfg: {stake_sports: ['soccer']}, load: () => ({}), save: () => {},
    evalAsync: async () => { w.t += 1.0; return JSON.stringify({s: 200, t: JSON.stringify({data: {x: 1}})}); },
  };
  const c = new StakeCollector(d);
  const before = c.ewmaRtt;
  await c.gql(Q_DETAIL, {f: 'a-b'}, 'refresh');
  assert.ok(c.ewmaRtt > before, 'legacy režim (bez networkPaced) si drží wall-clock RTT');
}


// --- 14. Governance: latenčná brzda regulátora reaguje na SKUTOČNÚ latenciu transportu, nikdy na queue
//         wait. Vysoké čakanie v rozpočte (8 s) pri zdravom transporte nebrzdí; zdraženie transportu brzdí
//         cez dôvod 'latency'. Diagnostika rozdeľuje request_latency_ms a queue_wait_ms.
{
  let t = 1000;
  const d = {now: () => t, sleep: async () => {}, cfg: {gov_rate_window_sec: 60}, load: () => ({}), save: () => {}};
  const rate = new AdaptiveRate(d, 'gov', 2, 1, 10);
  rate.useTransportTiming();
  const feed = (queueMs, latencyMs, n) => {
    for (let i = 0; i < n; i++) {
      t += 1;
      rate.recordTransportTiming(queueMs, latencyMs);
      rate.observe(t - 1, 'ok', 'refresh', false);
    }
  };
  feed(8000, 100, 20);        // zdravé transporty s veľkým lokálnym čakaním
  t += 61;
  rate.observe(t - 1, 'ok', 'refresh', false);   // vyhodnotenie okna
  let snap = rate.snapshot();
  assert.equal(snap.backoff_until, null, 'queue wait 8 s nebrzdí – latencia transportu je zdravá');
  assert.equal(snap.adjustments.length, 0, 'žiadna brzda z čakania rozpočtu');
  assert.equal(snap.request_latency_ms.count >= 20, true);
  assert.equal(snap.queue_wait_ms.count >= 20, true, 'queue wait diagnostika sa zbierá oddelene');
  feed(8000, 600, 20);        // transport zdražie (600 ms pri baseline ~100 ms)
  t += 61;
  rate.observe(t - 1, 'ok', 'refresh', false);
  snap = rate.snapshot();
  assert.ok(snap.backoff_until, 'zdraženie transportu brzdí');
  assert.equal(snap.last_adjustment && snap.last_adjustment.reason, 'latency', 'dôvod brzdy je latencia');
}

console.log('test-transport-timing.mjs: OK – transportné časovanie CDP overené');
