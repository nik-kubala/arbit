// Deterministické testy SYNOTtip verify receipt ({waitForReceipt: true}) a nezávislého 1s verify pollera.
import assert from 'node:assert/strict';
import {TiposCollector, SITES, API, INIT_API} from './tipos.mjs';

const vint = n => { const a = []; do { let b = n & 127; n = Math.floor(n / 128); if (n) b |= 128; a.push(b); } while (n); return Buffer.from(a); };
const pb = (f, p) => Buffer.isBuffer(p) ? Buffer.concat([vint(f * 8 + 2), vint(p.length), p]) : Buffer.concat([vint(f * 8), vint(p)]);
const pbEvent = i => Buffer.concat([pb(1, 900 + i), pb(2, Buffer.from('T' + i))]);
const listPage = (n, declared) => {
  const leagues = Buffer.concat(Array.from({length: n}, (_, i) => pb(5, pbEvent(i))));
  const country = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('21')), pb(2, Buffer.from('Krajina'))])),
    pb(2, pb(1, Buffer.concat([pb(1, Buffer.from('10')), pb(2, Buffer.from('Liga')), leagues])))]);
  const sport = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('28')), pb(2, Buffer.from('Futbal'))])), pb(4, country)]);
  return Buffer.concat([pb(1, pb(1, sport)), pb(3, declared)]).toString('base64');
};
const detailRv = (eventId, details) => {
  const games = pb(3, Buffer.concat(details.map(([id, tips]) =>
    pb(6, Buffer.concat([pb(1, id), ...tips.map(t => pb(4, pb(1, Buffer.from(String(t)))))])))));
  const ev = Buffer.concat([pb(1, eventId), pb(2, Buffer.from('Zapas')), pb(6, games)]);
  const league = pb(1, Buffer.concat([pb(1, Buffer.from('10')), pb(2, Buffer.from('Liga')), pb(5, ev)]));
  const sport = Buffer.concat([pb(1, Buffer.concat([pb(1, Buffer.from('28')), pb(2, Buffer.from('Futbal'))])),
    pb(4, Buffer.concat([pb(1, pb(1, Buffer.from('21'))), pb(2, league)]))]);
  return Buffer.concat([pb(1, pb(1, pb(1, sport)))]).toString('base64');
};

const DET = detailRv(4321, [[111, ['1', 'x', '2']]]);

function makeWorld(handler, extra = {}) {
  const w = {t: 1000, sent: [], uploadOpts: [], calls: [], state: {catAt: 1000}, plan: {at: 1000, wanted: {}, hot: {},
    generation: {synottip: 0}, capture_epoch: {synottip: '0123456789ab'}}};
  w.d = {
    now: () => w.t,
    sleep: ms => new Promise(r => setTimeout(() => { w.t += ms / 1000; r(); }, Math.min(ms, 20))),
    upload: async (item, opts) => {
      w.sent.push(item);
      w.uploadOpts.push({url: item.url, opts});
      return opts?.waitForReceipt ? true : undefined;
    },
    plan: () => w.plan,
    say: () => {},
    site: SITES.synottip,
    cfg: {synottip_sports: [28], synottip_list_sec: 1000, ...extra.cfg},
    load: () => w.state,
    save: o => { w.state = {...w.state, ...o}; },
    evalAsync: async expr => {
      const p = JSON.parse(/fetch\(("(?:[^"\\]|\\.)*")/.exec(expr)[1]);
      const body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1]));
      const ep = p.startsWith(API) ? p.slice(API.length) : p;
      if (ep !== INIT_API) w.calls.push({ep, body, t: w.t});
      const r = await handler(ep, body, w);
      if (ep === INIT_API) return JSON.stringify({s: 200, t: JSON.stringify({Result: 1, Token: 'abcdef0123456789abcdef0123456789', ReturnValue: ''})});
      return JSON.stringify({s: 200, t: JSON.stringify(r)});
    },
    ...extra.d,
  };
  return w;
}

// 1) verifyFixture posiela {waitForReceipt: true} a čaká na potvrdenie brány PRED odoslaním /api/ingest-verify-result.
{
  const events = [];
  const w = makeWorld((ep) => ({Result: 1, ReturnValue: ep === 'GetWebStandardEventExt' ? DET : listPage(1, 1)}));
  w.d.upload = async (item, opts) => {
    events.push({step: 'upload_start', opts});
    await new Promise(r => setTimeout(r, 25));
    events.push({step: 'upload_confirmed', opts});
    w.sent.push(item);
    return true;
  };
  const posted = [];
  w.d.api = async (p, init) => {
    if (p === '/api/ingest-verify') {
      return {ok: true, text: async () => JSON.stringify({by_site: {synottip: [
        {request_id: 'v1', fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: w.t + 10},
      ]}})};
    }
    events.push({step: 'verify_result', body: JSON.parse(init.body)});
    posted.push(JSON.parse(init.body));
    return {ok: true, text: async () => '{}'};
  };
  const col = new TiposCollector(w.d);
  await col.pollVerify();
  assert.deepEqual(posted, [{request_id: 'v1', ok: true}]);
  assert.deepEqual(events.map(e => e.step), ['upload_start', 'upload_confirmed', 'verify_result'],
    'receipt detailu sa musí potvrdiť PRED /api/ingest-verify-result');
  assert.deepEqual(events[0].opts, {waitForReceipt: true}, '_fetchDetail pre verify musí žiadať waitForReceipt: true');
}

// 2) Ak brána odmietne receipt (upload vráti false), verifyFixture vráti ok=false (žiadne falošné ok=true!).
{
  const w = makeWorld((ep) => ({Result: 1, ReturnValue: ep === 'GetWebStandardEventExt' ? DET : listPage(1, 1)}));
  w.d.upload = async () => false;
  const col = new TiposCollector(w.d);
  const res = await col.verifyFixture({fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: w.t + 10});
  assert.equal(res.ok, false, 'odmietnutý receipt nesmie hlásiť ok=true');
  assert.equal(res.status, 'fetch_failed');
}

// 3) Bežný detail (bez verify) nežiada waitForReceipt; súbežné verify počas letu povýši upload na waitForReceipt: true.
{
  const wNormal = makeWorld((ep) => ({Result: 1, ReturnValue: DET}), {cfg: {tipos_details: true}});
  wNormal.d.site = SITES.tipos;
  const colNormal = new TiposCollector(wNormal.d);
  await colNormal.detail('4321');
  assert.equal(wNormal.uploadOpts.length, 1);
  assert.equal(wNormal.uploadOpts[0].opts, undefined, 'bežný detail neposiela waitForReceipt');

  let releaseDetail;
  const gate = new Promise(r => { releaseDetail = r; });
  const wRace = makeWorld(async () => { await gate; return {Result: 1, ReturnValue: DET}; });
  const colRace = new TiposCollector({...wRace.d, networkPaced: true});
  const pBulk = colRace.detail('4321');
  await new Promise(r => setImmediate(r));
  const pVer = colRace.verifyFixture({fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: wRace.t + 10});
  await new Promise(r => setImmediate(r));
  releaseDetail();
  const [bRes, vRes] = await Promise.all([pBulk, pVer]);
  assert.ok(bRes && vRes.ok);
  assert.equal(wRace.calls.length, 1, 'deduplikácia detailu ostáva zachovaná');
  assert.deepEqual(wRace.uploadOpts[0].opts, {waitForReceipt: true}, 'súbežné verify povýši upload na waitForReceipt: true');
}

// 4) Nezávislý interval verify poller obslúži verify ticket POČAS pomalej strany zoznamu a po zastavení vyčistí timer.
{
  let releaseSlowList, listStarted;
  const slowListStarted = new Promise(r => { listStarted = r; });
  const slowListGate = new Promise(r => { releaseSlowList = r; });
  let ticketReady = false;
  const posted = [];
  const w = makeWorld(async (ep) => {
    if (ep === 'GetWebStandardEvents') {
      listStarted();
      await slowListGate;
      return {Result: 1, ReturnValue: listPage(1, 1)};
    }
    return {Result: 1, ReturnValue: DET};
  }, {d: {networkPaced: true, verifyPollMs: 50}});
  w.d.api = async (p, init) => {
    if (p === '/api/ingest-verify') {
      const list = ticketReady && !posted.length
        ? [{request_id: 'fast-ticket', fixture_id: '4321', market_ids: ['111'], selection_ids: ['2'], deadline_at: w.t + 30}]
        : [];
      return {ok: true, text: async () => JSON.stringify({by_site: {synottip: list}})};
    }
    posted.push(JSON.parse(init.body));
    return {ok: true, text: async () => '{}'};
  };
  const col = new TiposCollector(w.d);
  let stopFlag = false;
  const runP = col.run(() => stopFlag);
  await slowListStarted;
  assert.ok(col._verifyTimer !== null, 'run() musí spustiť interval verify pollera');
  // Lístok príde až keď pomalá strana zoznamu visí – interval poller ho vybaví bez čakania na koniec strany!
  ticketReady = true;
  const deadline = Date.now() + 2000;
  while (!posted.length && Date.now() < deadline) await new Promise(r => setTimeout(r, 20));
  assert.deepEqual(posted, [{request_id: 'fast-ticket', ok: true}],
    'verify ticket sa musí vybaviť nezávislým pollerom aj počas pomalej strany zoznamu');
  stopFlag = true;
  releaseSlowList();
  assert.equal(await runP, 'stopped');
  assert.equal(col._verifyTimer, null, 'interval poller sa musí vyčistiť pri ukončení run()');
}

console.log('test-synottip-verify-receipt: OK');
