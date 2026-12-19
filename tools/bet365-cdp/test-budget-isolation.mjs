// Deterministické regresné testy izolácie per-bookmaker rozpočtov (R20 Objective 1):
// 1. Záplava / 503 / 413 / pomalý POST na SYNOTtip nikdy nespôsobí dropy ani HoL blokáciu na Niké, Stake, Tipsporte.
// 2. Byte-bounded batching rozdeľuje veľké dávky na <= batchMaxBytes bez zbytočných 413 (samotná obria položka stále ide na 413).
// 3. Prioritný C4 receipt pruh predbieha hromadný backlog tej istej stávkovky, drží FIFO medzi receiptmi a prežije orezanie aj 503 requeue.
// 4. Globálny RAM strop (`globalMaxBytes`) s chránenou podlahou (`minSiteBytes`) orezáva len previnilcov – tiché stávkovky majú 0 dropov.
// 5. `router.purge('stake', isStakeOddsItem)` zmaže len Stake kurzové položky (presné bytes, markery a iné stávkovky nedotknuté).
// 6. Async gzip neblokuje event loop a `X-Surebet-Site` sa posiela na ingest aj na marker POSToch.
// 7. `main.mjs` integrácia: pomalý `ownTab('synottip')` neblokuje `ownTab('nike')` ani Stake `writeEpisodeRecord`,
//    a ne-receipt `upload()` je fire-and-forget (nečaká na pomalú bránu), zatiaľ čo `upload(item, {waitForReceipt: true})` čaká na ACK.
// Spustenie: node tools/bet365-cdp/test-budget-isolation.mjs
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import {setTimeout as wait} from 'node:timers/promises';
import {gunzipSync} from 'node:zlib';

import {createQueue, createSiteQueueRouter} from './queue.mjs';
import {createMarkerPoster} from './plan.mjs';

const decode = body => JSON.parse(gunzipSync(body).toString('utf8')).items;
const okResp = n => ({ok: true, status: 200, json: async () => ({ok: true, accepted: n, rejected: {}})});
const siteUrl = {
  synottip: 'https://sport.synottip.sk/api/events',
  nike: 'https://www.nike.sk/api/v1/matches',
  stake: 'https://stake.com/_api/graphql',
  tipsport: 'https://www.tipsport.sk/rest/offer/v2/match',
};
const makeItem = (site, id, padBytes = 64, extra = {}) => ({
  url: siteUrl[site],
  body: null,
  data: {id, pad: 'x'.repeat(padBytes)},
  captured_at: 1700000000,
  ...extra,
});

// ------------------------------------------------------------------ 1. SYNOTtip flood + stall/503/413 -> 0 starvation for Nike/Stake/Tipsport
{
  let synottipGateResolve;
  const synottipGate = new Promise(r => { synottipGateResolve = r; });
  const synottipStarted = [];
  const delivered = {synottip: [], nike: [], stake: [], tipsport: []};
  const seenHeaders = {synottip: new Set(), nike: new Set(), stake: new Set(), tipsport: new Set()};
  let synottipFails = 2;

  const api = async (pathname, init) => {
    assert.equal(pathname, '/api/ingest');
    const site = init.headers['X-Surebet-Site'];
    assert.ok(site in delivered, 'chýba alebo neplatný X-Surebet-Site: ' + site);
    seenHeaders[site].add(site);
    const items = decode(init.body);
    if (site === 'synottip') {
      synottipStarted.push(items.length);
      if (synottipStarted.length === 1) await synottipGate;    // prvý POST SYNOTtipu visí
      if (synottipFails > 0) {
        synottipFails--;
        return {ok: false, status: synottipFails === 1 ? 503 : 413};
      }
    }
    delivered[site].push(...items.map(i => i.data.id));
    return okResp(items.length);
  };

  let t = 1000;
  const router = createSiteQueueRouter({
    api,
    now: () => ++t,
    say: () => {},
    budgetFor: site => ({
      keep: site === 'synottip' ? 12 : 40,
      size: 10,
      bytes: site === 'synottip' ? 128 * 1024 : 256 * 1024,
      batchMaxBytes: 64 * 1024,
    }),
    globalMaxBytes: 1024 * 1024,
    minSiteBytes: 128 * 1024,
    asyncGzip: true,
  });

  // Zaplavíme SYNOTtip 40 veľkými položkami (pretečie len SYNOTtip vlastný limit) zatiaľ čo jeho 1. POST visí.
  for (let i = 0; i < 40; i++) router.enqueue(makeItem('synottip', 'syn-' + i, 4096));
  await wait(25);
  assert.equal(synottipStarted.length, 1, 'SYNOTtip prvý POST visí v letu');
  assert.ok(router.siteSummary('synottip').dropped > 0, 'SYNOTtip prekročil len svoj vlastný strop');

  // Kým SYNOTtip visí, Niké, Stake a Tipsport posielajú bežné aj C4 receipt položky a musia prejsť okamžite bez dropu!
  for (let i = 0; i < 6; i++) {
    router.enqueue(makeItem('nike', 'nike-' + i, 512));
    router.enqueue(makeItem('stake', 'stake-' + i, 512));
    router.enqueue(makeItem('tipsport', 'tip-' + i, 512));
  }
  const [rNike, rStake, rTip] = await Promise.all([
    router.receipt(makeItem('nike', 'nike-verify', 256)),
    router.receipt(makeItem('stake', 'stake-verify', 256)),
    router.receipt(makeItem('tipsport', 'tip-verify', 256)),
  ]);
  assert.equal(rNike, true, 'Niké C4 receipt musí prejsť kým SYNOTtip visí');
  assert.equal(rStake, true, 'Stake C4 receipt musí prejsť kým SYNOTtip visí');
  assert.equal(rTip, true, 'Tipsport C4 receipt musí prejsť kým SYNOTtip visí');

  // Necháme dobehnúť zreťazené flushe všetkých zdravých stávkoviek (SYNOTtip stále visí!).
  await Promise.all([router.flush('nike'), router.flush('stake'), router.flush('tipsport')]);
  await wait(25);
  for (const s of ['nike', 'stake', 'tipsport']) {
    assert.equal(router.siteSummary(s).dropped, 0, `${s} nesmie mať žiadny drop zo záplavy SYNOTtipu`);
    assert.equal(delivered[s].length, 7, `${s} muselo doručiť všetkých 6 bulk + 1 receipt kým SYNOTtip visí`);
    assert.ok(seenHeaders[s].has(s), `${s} poslal správnu hlavičku X-Surebet-Site`);
  }
  assert.equal(delivered.synottip.length, 0, 'SYNOTtip naozaj stále visel počas celého doručenia ostatných');

  // Uvoľníme SYNOTtip, nech dobehne aj cez 503 backoff (500 ms) a 413 split bez pádu.
  synottipGateResolve();
  for (let i = 0; i < 8; i++) {
    await wait(100);
    await router.flush('synottip');
  }
  assert.ok(delivered.synottip.length > 0, 'SYNOTtip sa po uvoľnení zotavil a doručil zostávajúce položky');
}

// ------------------------------------------------------------------ 2. Byte-bounded batching (<= batchMaxBytes) + single oversize 413
{
  const batches = [];
  const api = async (_p, init) => {
    const items = decode(init.body);
    const total = items.reduce((n, i) => n + Buffer.byteLength(JSON.stringify(i)), 0);
    batches.push({count: items.length, bytes: total, ids: items.map(i => i.data.id)});
    if (total > 5000) return {ok: false, status: 413};
    return okResp(items.length);
  };
  const {up, flush} = createQueue({
    api, now: () => 100, say: () => {},
    keep: 50, size: 30, bytes: 100 * 1024, batchMaxBytes: 4000, site: 'synottip',
  });
  // 5 položiek po ~1500 B -> batchMaxBytes=4000 rozdelí na [2, 2, 1] bez jediného 413!
  for (let i = 0; i < 5; i++) up.queue.push(makeItem('synottip', 'b-' + i, 1400));
  await flush();
  await wait(25);
  assert.deepEqual(batches.map(b => b.count), [2, 2, 1], 'dávky sa delia podľa batchMaxBytes na [2,2,1]');
  assert.equal(up.errors, 0, 'žiadne zbytočné HTTP 413');
  assert.equal(up.dropped, 0);

  // Jedna položka väčšia než batchMaxBytes (6000 B <= queue.bytes) sa stále odošle sama a pri 413 sa čisto zahodí.
  up.queue.push(makeItem('synottip', 'huge', 6000));
  await flush();
  assert.equal(up.dropped, 1, 'osamotená obria položka na 413 sa zahodí');
  assert.equal(up.error, 'HTTP 413');
}

// ------------------------------------------------------------------ 3. Priority C4 receipt lane: jumps bulk, FIFO among receipts, survives trim & 503 requeue
{
  const sentOrder = [];
  let releaseFirst;
  const firstHold = new Promise(r => { releaseFirst = r; });
  let callIdx = 0;
  const api = async (_p, init) => {
    callIdx++;
    const items = decode(init.body);
    sentOrder.push(items.map(i => i.data.id));
    if (callIdx === 1) {
      await firstHold;
      return {ok: false, status: 503};   // prvá bulk dávka zlyhá -> unsent sa vracia za čakajúce receipt položky!
    }
    return okResp(items.length);
  };
  const {up, flush, receipt} = createQueue({
    api, now: () => 100, say: () => {},
    keep: 4, size: 2, bytes: 64 * 1024, site: 'stake',
  });

  // 2 bulk položky odídu do prvého (zlyhávajúceho) POSTu, ďalšia 1 bulk čaká vo fronte.
  up.queue.push(makeItem('stake', 'bulk-1', 64), makeItem('stake', 'bulk-2', 64), makeItem('stake', 'bulk-3', 64));
  const firstFlush = flush();
  // Počas letu 1. POSTu prídu 2 C4 receipt položky a 2 ďalšie bulk položky (prekročia keep=4 -> musia sa dropnúť bulk, NIE receipt!).
  const pR1 = receipt(makeItem('stake', 'rcpt-1', 64));
  const pR2 = receipt(makeItem('stake', 'rcpt-2', 64));
  up.queue.push(makeItem('stake', 'bulk-4', 64), makeItem('stake', 'bulk-5', 64));

  // Uvoľníme 1. zlyhaný POST -> `unsent=[bulk-1, bulk-2]` sa vráti ZA `[rcpt-1, rcpt-2]` a keep=4 zahodí najstaršie bulk, nie receipt!
  releaseFirst();
  await firstFlush;
  assert.equal(up.queue[0].data.id, 'rcpt-1', 'rcpt-1 musí ostať prvý aj po 503 requeue');
  assert.equal(up.queue[1].data.id, 'rcpt-2', 'rcpt-2 musí zachovať FIFO hneď za rcpt-1');

  await flush();
  await wait(25);
  assert.equal(await pR1, true, 'rcpt-1 nesmie byť vyhodený pri trimovaní bulk položiek');
  assert.equal(await pR2, true, 'rcpt-2 nesmie byť vyhodený pri trimovaní bulk položiek');
  assert.deepEqual(sentOrder[1], ['rcpt-1', 'rcpt-2'], 'druhý POST poslal oba C4 receipt v FIFO pred vráteným bulk backlogom');
}

// ------------------------------------------------------------------ 3b. [P2-2] C4 receipt batch never piggybacks bulk items
{
  const batches = [];
  let releaseHold;
  const hold = new Promise(r => { releaseHold = r; });
  let first = true;
  const api = async (_p, init) => {
    const items = decode(init.body);
    batches.push(items.map(i => i.data.id));
    if (first) { first = false; await hold; }
    return okResp(items.length);
  };
  const {up, flush, receipt} = createQueue({
    api, now: () => 100, say: () => {},
    keep: 50, size: 10, bytes: 128 * 1024, batchMaxBytes: 64 * 1024, site: 'stake',
  });
  // Prvý POST obsadí busy; počas neho prídu 3 bulk + 2 C4 receipt (všetkých 5 by sa zmestilo do size=10).
  up.queue.push(makeItem('stake', 'in-flight', 64));
  const pFirst = flush();
  up.queue.push(makeItem('stake', 'bulk-a', 64), makeItem('stake', 'bulk-b', 64), makeItem('stake', 'bulk-c', 64));
  const pRa = receipt(makeItem('stake', 'rcpt-a', 64));
  const pRb = receipt(makeItem('stake', 'rcpt-b', 64));
  releaseHold();
  await pFirst;
  assert.equal(await pRa, true);
  assert.equal(await pRb, true);
  await wait(25);
  assert.deepEqual(batches, [
    ['in-flight'],
    ['rcpt-a', 'rcpt-b'],
    ['bulk-a', 'bulk-b', 'bulk-c'],
  ], 'C4 receipt dávka nikdy neberie so sebou bulk položky ani keď size=10 stačí; bulk ide hneď v zreťazenej dávke');
}

// ------------------------------------------------------------------ 4. Global RAM cap trims ONLY offending site above minSiteBytes floor
{
  const router = createSiteQueueRouter({
    api: () => new Promise(() => {}),   // nič sa neposiela – testujeme čisto pamäťový strop front
    now: () => 100,
    say: () => {},
    isStopped: () => true,
    budgetFor: () => ({keep: 200, size: 10, bytes: 100 * 1024, batchMaxBytes: 32 * 1024}),
    globalMaxBytes: 80 * 1024,
    minSiteBytes: 20 * 1024,
    asyncGzip: false,
  });

  // Zastavíme flush len na úrovni api() tým, že pushujeme priamo cez router.get(site) alebo cez router.enqueue s visiacim 1. POSTom.
  // Pre čisté meranie obsahu front bez spotrebovania 1. dávky použijeme router.get(site).up.queue.push(...).
  for (let i = 0; i < 6; i++) router.get('nike').up.queue.push(makeItem('nike', 'n-' + i, 2000));         // ~12.6 KiB (<= 20 KiB floor)
  for (let i = 0; i < 6; i++) router.get('stake').up.queue.push(makeItem('stake', 's-' + i, 2000));       // ~12.6 KiB (<= 20 KiB floor)
  for (let i = 0; i < 6; i++) router.get('tipsport').up.queue.push(makeItem('tipsport', 't-' + i, 2000)); // ~12.6 KiB (<= 20 KiB floor)
  // Teraz SYNOTtip natlačí 40 × ~2.1 KiB (~84 KiB), čím celkový súčet prekročí globalMaxBytes=80 KiB.
  for (let i = 0; i < 40; i++) router.get('synottip').up.queue.push(makeItem('synottip', 'syn-' + i, 2000));

  const sum = router.summary();
  assert.ok(sum.bytes <= 80 * 1024, `celkové bytes (${sum.bytes}) musia dodržať globalMaxBytes`);
  assert.equal(router.siteSummary('nike').dropped, 0, 'Niké pod podlahou minSiteBytes má 0 dropov');
  assert.equal(router.siteSummary('stake').dropped, 0, 'Stake pod podlahou minSiteBytes má 0 dropov');
  assert.equal(router.siteSummary('tipsport').dropped, 0, 'Tipsport pod podlahou minSiteBytes má 0 dropov');
  assert.equal(router.siteSummary('nike').queue, 6);
  assert.equal(router.siteSummary('stake').queue, 6);
  assert.equal(router.siteSummary('tipsport').queue, 6);
  assert.ok(router.siteSummary('synottip').dropped > 0, 'len previnilec SYNOTtip bol orezaný');
}

// ------------------------------------------------------------------ 5. Stake purge isolation (R17b fencing: keeps markers & other sites untouched)
{
  const router = createSiteQueueRouter({
    api: () => new Promise(() => {}),
    now: () => 100,
    say: () => {},
    budgetFor: () => ({keep: 50, size: 10, bytes: 64 * 1024, batchMaxBytes: 32 * 1024}),
  });
  router.get('nike').up.queue.push(makeItem('nike', 'n1', 500));
  router.get('synottip').up.queue.push(makeItem('synottip', 'sy1', 500));
  const stakeOdds1 = makeItem('stake', 'st1', 500, {generation: 7});
  const stakeOdds2 = makeItem('stake', 'st2', 500, {generation: 7});
  const stakeState = {url: 'https://stake.com/__surebet_state', body: null, data: {phase: 'stopping'}, captured_at: 1700000000, generation: 7};
  const stakeTraffic = {url: 'https://stake.com/__surebet_traffic', body: null, data: {bytes: 1}, captured_at: 1700000000, generation: 7};
  router.get('stake').up.queue.push(stakeOdds1, stakeState, stakeOdds2, stakeTraffic);

  const isStakeOddsItem = item => {
    const u = String(item && item.url || '');
    return /^https?:\/\/[^/]*stake\.com\//i.test(u) && !/\/__surebet_(?:blocked|state|traffic)$/.test(u);
  };
  const removed = router.purge('stake', isStakeOddsItem);
  assert.equal(removed, 2, 'purge odstráni presne 2 Stake kurzové položky');
  assert.equal(router.siteSummary('stake').queue, 2, 'Stake markery ostanú nedotknuté');
  assert.equal(router.siteSummary('nike').queue, 1, 'Niké fronta nedotknutá');
  assert.equal(router.siteSummary('synottip').queue, 1, 'SYNOTtip fronta nedotknutá');
  const expectedStakeBytes = Buffer.byteLength(JSON.stringify(stakeState)) + Buffer.byteLength(JSON.stringify(stakeTraffic));
  assert.equal(router.siteSummary('stake').bytes, expectedStakeBytes, 'bytes po purge presne sedia');
}

// ------------------------------------------------------------------ 6. MarkerPoster sends X-Surebet-Site + asyncGzip keeps event loop responsive
{
  const headersSeen = [];
  const poster = createMarkerPoster({
    api: async (_p, init) => {
      headersSeen.push(init.headers['X-Surebet-Site']);
      const body = JSON.stringify({ok: true, accepted: 1, rejected: {}});
      return {ok: true, status: 200, text: async () => body, json: async () => JSON.parse(body)};
    },
    now: () => Date.now() / 1000,
    say: () => {},
  });
  poster.post({url: 'https://www.tipsport.sk/__surebet_blocked', body: null, data: {status: 403}});
  await poster.flush(5);
  assert.deepEqual(headersSeen, ['tipsport'], 'createMarkerPoster musí posielať X-Surebet-Site');

  // Async gzip test: veľká ~2 MiB položka komprimovaná cez libuv threadpool nezablokuje súbežný timer.
  let ticksDuringFlush = 0;
  const iv = setInterval(() => { ticksDuringFlush++; }, 1);
  const {up, flush} = createQueue({
    api: async (_p, init) => {
      assert.ok(Buffer.isBuffer(init.body) && init.body.length > 0);
      assert.equal(init.headers['X-Surebet-Site'], 'synottip');
      return okResp(1);
    },
    now: () => 1000,
    say: () => {},
    keep: 10, size: 10, bytes: 16 * 1024 * 1024, asyncGzip: true, site: 'synottip',
  });
  // Náhodný nekomprimovateľný obsah (2 MiB) zaistí nenulový čas kompresie v zlib vlákne.
  const payload = crypto.randomBytes(1024 * 1024).toString('base64');
  up.queue.push(makeItem('synottip', 'heavy-async', 0, {data: {id: 'heavy-async', blob: payload}}));
  await flush();
  clearInterval(iv);
  assert.ok(ticksDuringFlush >= 1, `async gzip mal pustiť event loop (ticks=${ticksDuringFlush})`);
}

// ------------------------------------------------------------------ 7. main.mjs integration: per-site ownTab lock + fire-and-forget upload + receipt
{
  const WS_MAGIC = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
  const encodeWsFrame = text => {
    const p = Buffer.from(text, 'utf8');
    if (p.length < 126) return Buffer.concat([Buffer.from([0x81, p.length]), p]);
    const h = Buffer.alloc(4);
    h[0] = 0x81; h[1] = 126; h.writeUInt16BE(p.length, 2);
    return Buffer.concat([h, p]);
  };
  const attachWs = (socket, onMessage) => {
    let buf = Buffer.alloc(0);
    socket.on('data', chunk => {
      buf = Buffer.concat([buf, chunk]);
      while (buf.length >= 2) {
        const b0 = buf[0], b1 = buf[1], op = b0 & 0x0f, masked = (b1 & 0x80) !== 0;
        let len = b1 & 0x7f, off = 2;
        if (len === 126) { if (buf.length < 4) return; len = buf.readUInt16BE(2); off = 4; }
        else if (len === 127) { if (buf.length < 10) return; len = Number(buf.readBigUInt64BE(2)); off = 10; }
        const need = off + (masked ? 4 : 0) + len;
        if (buf.length < need) return;
        let payload = buf.subarray(off + (masked ? 4 : 0), need);
        if (masked) {
          const m = buf.subarray(off, off + 4);
          payload = Buffer.from(payload);
          for (let i = 0; i < payload.length; i++) payload[i] ^= m[i & 3];
        }
        buf = buf.subarray(need);
        if (op === 0x8) { try { socket.end(); } catch (_) {} return; }
        if (op === 0x1 || op === 0x2) onMessage(payload.toString('utf8'));
      }
    });
    return {
      send: obj => { if (!socket.destroyed) socket.write(encodeWsFrame(JSON.stringify(obj))); },
    };
  };

  let ctxSeq = 0, tabSeq = 0;
  let releaseSynottipTab;
  const synottipTabHold = new Promise(r => { releaseSynottipTab = r; });
  let firstTargetCreateHeld = false;
  const targets = new Map();

  const cdpServer = http.createServer((req, res) => {
    const port = cdpServer.address().port;
    if (req.url === '/json/version') {
      res.setHeader('Content-Type', 'application/json');
      return res.end(JSON.stringify({webSocketDebuggerUrl: `ws://127.0.0.1:${port}/devtools/browser/1`}));
    }
    if (req.url === '/json/list') {
      res.setHeader('Content-Type', 'application/json');
      return res.end(JSON.stringify([...targets.values()]));
    }
    if (req.url.startsWith('/json/close/')) {
      targets.delete(decodeURIComponent(req.url.slice('/json/close/'.length)));
      return res.end('Target is closing');
    }
    res.writeHead(404).end();
  });
  cdpServer.on('upgrade', (req, socket) => {
    const accept = crypto.createHash('sha1').update(String(req.headers['sec-websocket-key'] || '') + WS_MAGIC).digest('base64');
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + '\r\n\r\n');
    const port = cdpServer.address().port;
    const isBrowser = req.url.startsWith('/devtools/browser/');
    const ws = attachWs(socket, async raw => {
      const msg = JSON.parse(raw);
      if (isBrowser) {
        if (msg.method === 'Target.createBrowserContext') {
          const id = 'ctx-' + (++ctxSeq);
          return ws.send({id: msg.id, result: {browserContextId: id}});
        }
        if (msg.method === 'Target.createTarget') {
          const isFirst = !firstTargetCreateHeld;
          if (isFirst) {
            firstTargetCreateHeld = true;
            await synottipTabHold;    // 1. karta (synottip) visí v Target.createTarget
          }
          const tid = 't-' + (++tabSeq);
          targets.set(tid, {id: tid, type: 'page', url: 'about:blank', webSocketDebuggerUrl: `ws://127.0.0.1:${port}/devtools/page/${tid}`});
          return ws.send({id: msg.id, result: {targetId: tid}});
        }
        return ws.send({id: msg.id, result: {}});
      }
      if (msg.method === 'Page.getFrameTree') return ws.send({id: msg.id, result: {frameTree: {frame: {id: 'MAIN'}}}});
      if (msg.method === 'Target.getTargets') return ws.send({id: msg.id, result: {targetInfos: []}});
      return ws.send({id: msg.id, result: {}});
    });
  });

  // API server: zdrží SYNOTtip upload o 300 ms, ostatné stávkovky vybaví okamžite.
  const ingestHeaders = [];
  const apiServer = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', c => chunks.push(c));
    req.on('end', async () => {
      const site = String(req.headers['x-surebet-site'] || '');
      ingestHeaders.push(site);
      let count = 1;
      try { count = decode(Buffer.concat(chunks)).length; } catch (_) {}
      if (site === 'synottip') await wait(300);
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ok: true, accepted: count, rejected: {}}));
    });
  });

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'budget-iso-main-'));
  let childOut = '';
  try {
    await once(cdpServer.listen(0, '127.0.0.1'), 'listening');
    await once(apiServer.listen(0, '127.0.0.1'), 'listening');
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({sites: ['nike', 'synottip', 'stake']}));

    const testScript = `
      import assert from 'node:assert/strict';
      import fs from 'node:fs';
      import path from 'node:path';
      import {setTimeout as wait} from 'node:timers/promises';
      const {ownTab, closeOwnTarget, upload, router, writeEpisodeRecord} = await import('./main.mjs');

      // 1. Pomalý ownTab('synottip') nesmie blokovať ownTab('nike') ani Stake writeEpisodeRecord().
      const synPromise = ownTab('synottip');
      await wait(30);
      const t0 = Date.now();
      const nikeTab = await ownTab('nike');
      const nikeMs = Date.now() - t0;
      assert.ok(nikeTab && nikeTab.s && nikeTab.targetId, 'Niké ownTab uspel zatiaľ čo SYNOTtip visí');
      assert.ok(nikeMs < 500, 'Niké ownTab nebol blokovaný SYNOTtipom: ' + nikeMs + 'ms');

      const ep0 = Date.now();
      await writeEpisodeRecord({generation: 1, phase: 'running'});
      const epMs = Date.now() - ep0;
      assert.ok(epMs < 200, 'Stake writeEpisodeRecord (stateLock) nebol blokovaný pomalým ownTab: ' + epMs + 'ms');
      const savedState = JSON.parse(fs.readFileSync(path.join(process.env.SUREBET_DATA_DIR, 'state.json'), 'utf8'));
      assert.equal(savedState.stake_episode?.generation, 1, 'state.json obsahuje zapísanú Stake epizódu');
      assert.equal(savedState.tabs?.nike, nikeTab.targetId, 'state.json zachoval aj Niké kartu (žiadny lost update)');

      // 2. Fire-and-forget non-receipt upload() sa vráti okamžite bez čakania na 300ms SYNOTtip POST.
      const u0 = Date.now();
      const uRes = await upload({url: 'https://sport.synottip.sk/api/events', body: null, data: {id: 'syn-bg'}, captured_at: 1700000000});
      const uMs = Date.now() - u0;
      assert.equal(uRes, undefined, 'ne-receipt upload je fire-and-forget (undefined)');
      assert.ok(uMs < 100, 'ne-receipt upload nečakal na 300ms POST: ' + uMs + 'ms');

      // 3. Kým 300ms SYNOTtip POST beží, Stake C4 receipt prejde okamžite (< 150ms).
      const r0 = Date.now();
      const rOk = await upload({url: 'https://stake.com/_api/graphql', body: null, data: {id: 'stake-c4'}, captured_at: 1700000000}, {waitForReceipt: true});
      const rMs = Date.now() - r0;
      assert.equal(rOk, true, 'Stake C4 receipt uspel nezávisle od SYNOTtipu');
      assert.ok(rMs < 200, 'Stake C4 receipt nečakal na 300ms SYNOTtip POST: ' + rMs + 'ms');

      // Signalizujeme rodičovi aby uvoľnil SYNOTtip ownTab a čistý dobeh.
      process.stdout.write('RELEASE_SYNOTTIP\\n');
      const synTab = await synPromise;
      await closeOwnTarget(nikeTab);
      await closeOwnTarget(synTab);
      try { nikeTab.s.close(); } catch (_) {}
      try { synTab.s.close(); } catch (_) {}
      await router.flush();
      process.stdout.write('MAIN_ISOLATION_OK\\n');
    `;

    const child = spawn(process.execPath, ['--input-type=module', '-e', testScript], {
      stdio: ['ignore', 'pipe', 'pipe'],
      cwd: import.meta.dirname,
      env: {
        PATH: process.env.PATH,
        SUREBET_MAIN_NO_AUTOSTART: '1',
        SUREBET_SERVER: `http://127.0.0.1:${apiServer.address().port}`,
        SUREBET_TOKEN: 'local-test',
        SUREBET_CDP_PORT: String(cdpServer.address().port),
        SUREBET_CONFIG: path.join(dir, 'config.json'),
        SUREBET_DATA_DIR: dir,
      },
    });
    child.stdout.on('data', b => {
      const s = b.toString('utf8');
      childOut += s;
      if (s.includes('RELEASE_SYNOTTIP')) releaseSynottipTab();
    });
    child.stderr.on('data', b => { childOut += b.toString('utf8'); });

    const [code] = await once(child, 'exit');
    assert.equal(code, 0, 'main.mjs isolation test failed:\n' + childOut);
    assert.ok(childOut.includes('MAIN_ISOLATION_OK'), childOut);
    assert.ok(ingestHeaders.includes('synottip') && ingestHeaders.includes('stake'), 'X-Surebet-Site dorazili pre synottip aj stake');
  } finally {
    releaseSynottipTab?.();
    cdpServer.closeAllConnections?.();
    cdpServer.close();
    apiServer.closeAllConnections?.();
    apiServer.close();
    fs.rmSync(dir, {recursive: true, force: true, maxRetries: 5});
  }
}

console.log('test-budget-isolation.mjs: OK (per-site queue isolation, byte-bounded batches, C4 priority, RAM floor, Stake purge, async gzip, main.mjs locks)');
