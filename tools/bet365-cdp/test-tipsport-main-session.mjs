// Loopback testy bootstrapu a obnovy Tipsport relácie v main.mjs (bez Chrome a bez siete):
// 1. Unit testy hasValidJsessionCookie a waitTipsportSessionReady (čakanie na readyState === 'complete',
//    checkLanding po načítaní DOM, overenie platného JSESSIONID bez úniku hodnoty, okamžité fail-closed
//    na ledger.incomplete 403/302/challenge a timeout pri nedočítanej stránke).
// 2. Plný loopback tipsportLoop proti falošnému CDP + bráne:
//    (a) replay incidentu proxmox2 (expirácia zrelej karty -> 1. čerstvá karta 401 SESSION_DOES_NOT_EXIST
//        -> 1/1 čistá obnova s novým izolovaným kontextom -> 3. karta 200 OK, 0 blokácií, 0 únikov JSESSIONID);
//    (b) 2. po sebe idúca čerstvá karta 401 SESSION_DOES_NOT_EXIST -> okamžitý fail-closed /__surebet_blocked (401);
//    (c) ne-SESSION_DOES_NOT_EXIST 401 hneď po expirácii -> okamžitý fail-closed /__surebet_blocked (401) bez 2. pokusu.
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

const WS_MAGIC = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const CANARY_JSESSION = 'CANARY_JSESSIONID_SECRET_999';
const FUTURE = '2026-12-25T18:00:00.000+01:00';
const V2_OK_JSON = JSON.stringify({
  pagination: {page: 1, nextPage: false, limit: 3000, offset: 0},
  offerSuperSports: [{
    id: {superSportId: 20}, name: 'Hádzaná', matchesTotalCount: 1,
    tabs: [{
      matchView: '20', subTabs: [],
      offerCompetitionAnnuals: [{
        name: 'Liga',
        matches: [{
          id: 8424987, nameFull: 'A - B', dateClosed: FUTURE, inLive: false,
          superSportId: 20, competitionId: 100, competitionAnnualId: 6010,
          participantHome: 'A', participantVisiting: 'B', url: '/x',
          countEventTables: 1, oppRows: [],
        }],
      }],
    }],
  }],
});
const EXPIRED_401 = {
  s: 401, http_status: 401, retry: null,
  content_type: 'application/json', cf_ray: 'a65e1520a92446d5-BTS',
  error_code: 'SESSION_DOES_NOT_EXIST',
};
const UNAUTH_401 = {
  s: 401, http_status: 401, retry: null,
  content_type: 'application/json', cf_ray: 'a65e1520a92446d5-BTS',
  error_code: 'UNAUTHORIZED',
};

function encodeWsFrame(text) {
  const payload = Buffer.from(text, 'utf8');
  if (payload.length < 126) return Buffer.concat([Buffer.from([0x81, payload.length]), payload]);
  const hdr = Buffer.alloc(4);
  hdr[0] = 0x81;
  hdr[1] = 126;
  hdr.writeUInt16BE(payload.length, 2);
  return Buffer.concat([hdr, payload]);
}

function attachWs(socket, onMessage, onClose) {
  let buf = Buffer.alloc(0);
  socket.on('error', () => {});
  socket.on('data', chunk => {
    buf = Buffer.concat([buf, chunk]);
    while (buf.length >= 2) {
      const b0 = buf[0], b1 = buf[1];
      const opcode = b0 & 0x0f;
      const masked = (b1 & 0x80) !== 0;
      let len = b1 & 0x7f;
      let off = 2;
      if (len === 126) {
        if (buf.length < 4) return;
        len = buf.readUInt16BE(2);
        off = 4;
      } else if (len === 127) {
        if (buf.length < 10) return;
        len = Number(buf.readBigUInt64BE(2));
        off = 10;
      }
      const need = off + (masked ? 4 : 0) + len;
      if (buf.length < need) return;
      let payload = buf.subarray(off + (masked ? 4 : 0), need);
      if (masked) {
        const mask = buf.subarray(off, off + 4);
        payload = Buffer.from(payload);
        for (let i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];
      }
      buf = buf.subarray(need);
      if (opcode === 0x8) { try { socket.end(); } catch (_) {} return; }
      if (opcode === 0x1 || opcode === 0x2) onMessage(payload.toString('utf8'));
    }
  });
  socket.on('close', () => { if (onClose) onClose(); });
  return {
    send(obj) { if (!socket.destroyed) socket.write(encodeWsFrame(JSON.stringify(obj))); },
    close() { try { socket.end(); } catch (_) {} },
  };
}

async function until(fn, timeoutMs = 15000, msg = 'timed out') {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (fn()) return;
    await wait(40);
  }
  throw new Error(typeof msg === 'function' ? msg() : msg);
}

// ------------------------------------------------------------------ 1. Unit tests of main.mjs session bootstrap helpers
{
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tipsport-boot-unit-'));
  let childOut = '';
  try {
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({sites: ['tipsport']}));
    const script = `
      import assert from 'node:assert/strict';
      const {hasValidJsessionCookie, waitTipsportSessionReady, sampleBudget} = await import('./main.mjs');

      // hasValidJsessionCookie
      const t0 = 1_800_000_000;
      assert.equal(hasValidJsessionCookie([], t0), false);
      assert.equal(hasValidJsessionCookie([{name: 'OTHER', value: 'abc'}], t0), false);
      assert.equal(hasValidJsessionCookie([{name: 'JSESSIONID', value: ''}], t0), false);
      assert.equal(hasValidJsessionCookie([{name: 'JSESSIONID', value: 'null'}], t0), false);
      assert.equal(hasValidJsessionCookie([{name: 'JSESSIONID', value: 'undefined'}], t0), false);
      assert.equal(hasValidJsessionCookie([{name: 'JSESSIONID', value: 'abc', expires: t0 - 1}], t0), false);
      assert.equal(hasValidJsessionCookie([{name: 'JSESSIONID', value: 'abc', expires: -1}], t0), true);
      assert.equal(hasValidJsessionCookie([{name: 'JSESSIONID', value: 'abc', expires: t0 + 300}], t0), true);

      // waitTipsportSessionReady: waits for readyState === 'complete', then checkLanding, then JSESSIONID + settle
      {
        let now = t0, readyCalls = 0, cookieCalls = 0;
        const order = [];
        const ledger = {documentOK: true, incomplete: null, fail(r) { if (!this.incomplete) this.incomplete = r; }};
        const tab = {
          evaluateAsync: async expr => {
            if (expr.includes('readyState')) {
              readyCalls++;
              order.push('ready:' + readyCalls);
              return readyCalls >= 3;
            }
            if (expr.includes('just a moment')) {
              order.push('landing');
              return false;
            }
            throw new Error('unexpected expr: ' + expr);
          },
          s: {
            send: async method => {
              assert.equal(method, 'Network.getCookies');
              cookieCalls++;
              order.push('cookies:' + cookieCalls);
              return {cookies: cookieCalls >= 2 ? [{name: 'JSESSIONID', value: '${CANARY_JSESSION}', expires: -1}] : []};
            },
          },
        };
        const ok = await waitTipsportSessionReady(tab, ledger, {
          nowFn: () => now,
          sleepFn: async ms => { now += ms / 1000; },
          timeoutMs: 5000, pollMs: 100, settleMs: 500,
        });
        assert.equal(ok, true);
        assert.deepEqual(order, ['ready:1', 'ready:2', 'ready:3', 'landing', 'cookies:1', 'cookies:2']);
        assert.ok(now - t0 >= 0.79 && now - t0 <= 0.85, 'čakanie zahŕňa 2×100ms ready + 100ms cookie + 500ms settle');
      }

      // waitTipsportSessionReady: immediate fail-closed on ledger.incomplete (e.g. 403/302) without spinning
      {
        let now = t0, evals = 0;
        const ledger = {documentOK: false, incomplete: 'main_document_status:403', fail(r) { if (!this.incomplete) this.incomplete = r; }};
        const tab = {evaluateAsync: async () => { evals++; return true; }, s: {send: async () => ({cookies: []})}};
        await assert.rejects(
          () => waitTipsportSessionReady(tab, ledger, {nowFn: () => now, sleepFn: async ms => { now += ms / 1000; }}),
          /main_document_status:403/,
        );
        assert.equal(evals, 0);
        assert.equal(now, t0);
      }

      // waitTipsportSessionReady: DOM challenge caught in checkLanding after readyState === 'complete'
      {
        let now = t0;
        const ledger = {documentOK: true, incomplete: null, fail(r) { if (!this.incomplete) this.incomplete = r; }};
        const tab = {
          evaluateAsync: async expr => expr.includes('readyState') ? true : true,
          s: {send: async () => { throw new Error('must not query cookies on challenge'); }},
        };
        await assert.rejects(
          () => waitTipsportSessionReady(tab, ledger, {nowFn: () => now, sleepFn: async ms => { now += ms / 1000; }}),
          /main_document_status:challenge/,
        );
        assert.equal(ledger.incomplete, 'main_document_status:challenge');
      }

      // waitTipsportSessionReady: incomplete document timeout fails closed (and still catches stalled challenge DOM)
      {
        let now = t0;
        const ledger = {documentOK: true, incomplete: null, fail(r) { if (!this.incomplete) this.incomplete = r; }};
        const tab = {evaluateAsync: async () => false, s: {send: async () => ({cookies: []})}};
        await assert.rejects(
          () => waitTipsportSessionReady(tab, ledger, {
            nowFn: () => now, sleepFn: async ms => { now += ms / 1000; }, timeoutMs: 300, pollMs: 100,
          }),
          /nedočítala/,
        );

        let now2 = t0;
        const ledger2 = {documentOK: true, incomplete: null, fail(r) { if (!this.incomplete) this.incomplete = r; }};
        const tab2 = {
          evaluateAsync: async expr => expr.includes('readyState') ? false : true,
          s: {send: async () => ({cookies: []})},
        };
        await assert.rejects(
          () => waitTipsportSessionReady(tab2, ledger2, {
            nowFn: () => now2, sleepFn: async ms => { now2 += ms / 1000; }, timeoutMs: 200, pollMs: 100,
          }),
          /main_document_status:challenge/,
        );
      }

      // waitTipsportSessionReady: missing/invalid JSESSIONID throws without leaking any cookie value
      {
        let now = t0;
        const ledger = {documentOK: true, incomplete: null, fail(r) { if (!this.incomplete) this.incomplete = r; }};
        const tab = {
          evaluateAsync: async expr => expr.includes('readyState') ? true : false,
          s: {send: async () => ({cookies: [{name: 'JSESSIONID', value: 'null'}]})},
        };
        await assert.rejects(
          () => waitTipsportSessionReady(tab, ledger, {
            nowFn: () => now, sleepFn: async ms => { now += ms / 1000; }, timeoutMs: 200, pollMs: 100,
          }),
          /chýba JSESSIONID/,
        );
      }

      // waitTipsportSessionReady: abnormal tab close mid-settle throws (enters catch -> exponential retry backoff),
      // while explicit disable/pause (stop() === true) still returns false cleanly
      {
        let now = t0, sleeps = 0;
        const ledger = {documentOK: true, incomplete: null, fail(r) { if (!this.incomplete) this.incomplete = r; }};
        const tab = {
          closed: false,
          evaluateAsync: async expr => expr.includes('readyState') ? true : false,
          s: {send: async () => ({cookies: [{name: 'JSESSIONID', value: '${CANARY_JSESSION}', expires: -1}]})},
        };
        await assert.rejects(
          () => waitTipsportSessionReady(tab, ledger, {
            nowFn: () => now,
            sleepFn: async ms => { now += ms / 1000; sleeps++; if (sleeps === 2) tab.closed = true; },
            timeoutMs: 5000, pollMs: 100, settleMs: 500,
          }),
          /karta sa zatvorila počas inicializácie/,
        );

        let paused = false;
        const tab2 = {
          closed: false,
          evaluateAsync: async expr => expr.includes('readyState') ? true : false,
          s: {send: async () => ({cookies: [{name: 'JSESSIONID', value: '${CANARY_JSESSION}', expires: -1}]})},
        };
        const stopped = await waitTipsportSessionReady(tab2, ledger, {
          stop: () => paused,
          nowFn: () => now,
          sleepFn: async ms => { now += ms / 1000; paused = true; },
          timeoutMs: 5000, pollMs: 100, settleMs: 500,
        });
        assert.equal(stopped, false, 'd.off()/d.paused() vráti false čisto');
      }
      // Chance používa tú istú platformu, ale dokument aj relácia musia patriť jej vlastnému originu.
      for (const mode of ['ready', 'off', 'missing', 'wrongOrigin', 'challenge', 'denied', 'ledger']) {
        const origin = 'https://www.chance.sk';
        let ms = 0, checks = 0;
        const ledger = {documentOK: false, fail(r) { this.incomplete ??= r; }};
        const tab = {
          evaluateAsync: async expr => {
            if (!expr.includes('readyState')) return mode === 'challenge';
            return expr.includes(origin) && mode !== 'wrongOrigin' && ms >= 200;
          },
          s: {send: async (method, args) => {
            assert.equal(method, 'Network.getCookies');
            assert.deepEqual(args.urls, [origin + '/']);
            assert.ok(ledger.documentOK && ms >= 200);
            checks++;
            return {cookies: mode !== 'missing' && ms >= 300
              ? [{name: 'JSESSIONID', value: '${CANARY_JSESSION}', expires: -1}] : []};
          }},
        };
        const ready = () => waitTipsportSessionReady(tab, ledger, {
          origin, timeoutMs: 1000, nowFn: () => t0 + ms / 1000,
          stop: () => mode === 'off' && ms >= 100,
          sleepFn: async delay => {
            ms += delay;
            ledger.documentOK = true;
            if (mode === 'denied') ledger.fail('main_document_status:403');
            if (mode === 'ledger' && ms >= 400) ledger.fail('network_reset');
          },
        });
        if (mode === 'ready') {
          assert.equal(await ready(), true);
          assert.ok(ms >= 800 && checks >= 2);
        } else if (mode === 'off') {
          assert.equal(await ready(), false);
          assert.equal(checks, 0);
        } else {
          await assert.rejects(ready);
          if (mode === 'challenge') assert.equal(ledger.incomplete, 'main_document_status:challenge');
          if (mode === 'denied') assert.equal(ledger.incomplete, 'main_document_status:403');
          if (mode !== 'missing' && mode !== 'ledger') assert.equal(checks, 0);
        }
      }

      // Obe rýchlosti v status.json sa odvodia z tej istej epizódy a zaniknú spolu s ňou.
      {
        const holder = {connected: true, collector: {networkPaced: true, admitted: 2, stat: {requests: 1}}};
        assert.equal(sampleBudget('chance', holder, () => t0).actual_rps, null);
        holder.collector.admitted += 10;
        holder.collector.stat.requests += 8;
        const sample = sampleBudget('chance', holder, () => t0 + 20);
        assert.equal(sample.actual_rps, 0.5);
        assert.equal(sample.background_rps, 0.1);
        holder.collector = {admitted: 1};
        assert.equal(sampleBudget('chance', holder, () => t0 + 40).actual_rps, null);
      }
    `;
    const child = spawn(process.execPath, ['--input-type=module', '-e', script], {
      cwd: import.meta.dirname,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: {
        PATH: process.env.PATH,
        SUREBET_MAIN_NO_AUTOSTART: '1',
        SUREBET_SERVER: 'http://127.0.0.1:1',
        SUREBET_TOKEN: 'unit-test',
        SUREBET_CONFIG: path.join(dir, 'config.json'),
        SUREBET_DATA_DIR: dir,
      },
    });
    child.stdout.on('data', d => { childOut += d; });
    child.stderr.on('data', d => { childOut += d; });
    const [code] = await once(child, 'exit');
    assert.equal(code, 0, 'main.mjs bootstrap unit test failed:\n' + childOut);
    assert.ok(!childOut.includes(CANARY_JSESSION), 'JSESSIONID sa nesmie objaviť vo výstupe');
  } finally {
    fs.rmSync(dir, {recursive: true, force: true});
  }
}

// ------------------------------------------------------------------ 2. Full loopback tipsportLoop tests against fake CDP + Gateway
async function runTipsportLoopScenario({name, episodeReplies, expectBlocks, expectOkUploadsAfterEpisode = null, expectMaxEpisodes = 4}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `tipsport-loop-${name}-`));
  let ctxSeq = 0, tabSeq = 0;
  const contexts = new Map();
  const targets = new Map();
  const pageSockets = new Map();
  const readyPollsByTarget = new Map();
  const apiCallsByEpisode = new Map();
  const uploads = [];
  const state = {disabled: []};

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
      const id = decodeURIComponent(req.url.slice('/json/close/'.length));
      targets.delete(id);
      for (const s of pageSockets.get(id) || []) s.close();
      return res.end('Target is closing');
    }
    res.writeHead(404).end();
  });

  cdpServer.on('upgrade', (req, socket) => {
    const accept = crypto.createHash('sha1').update(String(req.headers['sec-websocket-key'] || '') + WS_MAGIC).digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
      'Upgrade: websocket\r\n' +
      'Connection: Upgrade\r\n' +
      `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );
    const port = cdpServer.address().port;
    if (req.url === '/devtools/browser/1') {
      let ownCtx = null;
      const ws = attachWs(socket, raw => {
        const m = JSON.parse(raw);
        if (m.method === 'Target.createBrowserContext') {
          const id = 'ctx-' + ++ctxSeq;
          ownCtx = {id, closed: false};
          contexts.set(id, ownCtx);
          return ws.send({id: m.id, result: {browserContextId: id}});
        }
        if (m.method === 'Target.createTarget') {
          const ep = ++tabSeq;
          const id = 't-' + ep;
          targets.set(id, {
            id, type: 'page', episode: ep,
            browserContextId: m.params?.browserContextId || null,
            webSocketDebuggerUrl: `ws://127.0.0.1:${port}/devtools/page/${id}`,
          });
          return ws.send({id: m.id, result: {targetId: id}});
        }
        if (m.method === 'Browser.getWindowForTarget') return ws.send({id: m.id, result: {windowId: 1}});
        return ws.send({id: m.id, result: {}});
      }, () => { if (ownCtx) ownCtx.closed = true; });
      return;
    }
    const tid = decodeURIComponent(req.url.slice('/devtools/page/'.length));
    const ep = Number(tid.replace(/^t-/, ''));
    const list = pageSockets.get(tid) || new Set();
    pageSockets.set(tid, list);
    const ws = attachWs(socket, raw => {
      const m = JSON.parse(raw);
      if (m.method === 'Page.getFrameTree') return ws.send({id: m.id, result: {frameTree: {frame: {id: 'frame-1'}}}});
      if (m.method === 'Target.getTargets') return ws.send({id: m.id, result: {targetInfos: []}});
      if (m.method === 'Page.navigate') {
        if (m.params?.url && m.params.url !== 'about:blank') {
          ws.send({
            method: 'Fetch.requestPaused',
            params: {
              requestId: 'doc-' + tid, responseStatusCode: 200,
              resourceType: 'Document', frameId: 'frame-1', responseHeaders: [],
            },
          });
        }
        return ws.send({id: m.id, result: {}});
      }
      if (m.method === 'Network.getCookies') {
        return ws.send({id: m.id, result: {cookies: [{name: 'JSESSIONID', value: CANARY_JSESSION, expires: -1}]}});
      }
      if (m.method === 'Runtime.evaluate') {
        const expr = String(m.params?.expression || '');
        if (expr.includes('document.readyState')) {
          const n = (readyPollsByTarget.get(tid) || 0) + 1;
          readyPollsByTarget.set(tid, n);
          // 1. poll je 'loading', 2. poll je 'complete' -> overí, že main.mjs naozaj čaká na dokončenie /kurzy
          return ws.send({id: m.id, result: {result: {value: n >= 2}}});
        }
        if (expr.includes('just a moment')) {
          return ws.send({id: m.id, result: {result: {value: false}}});
        }
        const idx = apiCallsByEpisode.get(ep) || 0;
        apiCallsByEpisode.set(ep, idx + 1);
        const replyFn = episodeReplies[ep];
        const value = replyFn ? replyFn(idx) : {s: 200, t: V2_OK_JSON, retry: null};
        return ws.send({id: m.id, result: {result: {value}}});
      }
      return ws.send({id: m.id, result: {}});
    }, () => { list.delete(ws); });
    list.add(ws);
  });

  const apiServer = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const bodyText = Buffer.concat(chunks).toString('utf8');
    res.setHeader('Content-Type', 'application/json');
    if (req.url.startsWith('/api/ingest-wanted')) {
      return res.end(JSON.stringify({
        at: Date.now() / 1000,
        disabled: state.disabled,
        wanted: {tipsport: []},
        hot: {tipsport: []},
        detail: {tipsport: []},
      }));
    }
    if (req.url === '/api/ingest-verify') return res.end(JSON.stringify({by_site: {tipsport: []}}));
    if (req.url === '/api/ingest') {
      const raw = req.headers['x-gzip'] === '1' ? gunzipSync(Buffer.concat(chunks)).toString('utf8') : bodyText;
      const {items = []} = JSON.parse(raw || '{}');
      for (const it of items) {
        uploads.push(it);
        if (String(it.url || '').endsWith('/__surebet_blocked') && !state.disabled.includes('tipsport')) {
          state.disabled.push('tipsport');
        }
      }
      return res.end(JSON.stringify({ok: true, accepted: items.length, rejected: {}}));
    }
    res.end(JSON.stringify({ok: true}));
  });

  let app = null, out = '';
  try {
    await once(cdpServer.listen(0, '127.0.0.1'), 'listening');
    await once(apiServer.listen(0, '127.0.0.1'), 'listening');
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({sites: ['tipsport']}));
    fs.writeFileSync(path.join(dir, 'bookmakers.json'), JSON.stringify({
      schema: 'surebet-bookmakers-config/1',
      bookmakers: {tipsport: {enabled: true, desired_max_rps: 10, initial_rps: 10, workers: 1}},
    }));
    fs.writeFileSync(path.join(dir, 'proxies.json'), JSON.stringify({
      bookmakers: {tipsport: {enabled: false, mode: 'direct'}},
    }));
    const preload = `
      const origInterval = globalThis.setInterval;
      globalThis.setInterval = (fn, ms, ...args) => origInterval(fn, ms >= 1000 ? 100 : ms, ...args);
      const origSetTimeout = globalThis.setTimeout;
      globalThis.setTimeout = (fn, ms, ...args) => origSetTimeout(
        fn,
        ms >= 5000 ? 120 : (ms >= 500 ? 30 : (ms >= 100 ? 15 : ms)),
        ...args,
      );
    `;
    app = spawn(process.execPath, ['--input-type=module', '-e', preload + "await import('./main.mjs');"], {
      cwd: import.meta.dirname,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: {
        PATH: process.env.PATH,
        SUREBET_SERVER: `http://127.0.0.1:${apiServer.address().port}`,
        SUREBET_TOKEN: 'loopback-test',
        SUREBET_CDP_PORT: String(cdpServer.address().port),
        SUREBET_CONFIG: path.join(dir, 'config.json'),
        SUREBET_BOOKMAKERS_CONFIG: path.join(dir, 'bookmakers.json'),
        SUREBET_PROXIES_FILE: path.join(dir, 'proxies.json'),
        SUREBET_DATA_DIR: dir,
        SUREBET_REQUIRE_PLAN: '1',
      },
    });
    app.stdout.on('data', d => { out += d; });
    app.stderr.on('data', d => { out += d; });

    const blocks = () => uploads.filter(u => String(u.url || '').endsWith('/__surebet_blocked'));
    const odds = () => uploads.filter(u => String(u.url || '').includes('/rest/offer/'));

    if (expectBlocks > 0) {
      await until(() => blocks().length >= expectBlocks && tabSeq <= expectMaxEpisodes, 12000,
        () => `${name}: expected ${expectBlocks} block(s), got ${blocks().length}, tabs=${tabSeq}\n${out}`);
      // Počkaj ešte 400 ms, aby sa dokázalo, že po zákaze sa neotvorí žiadna ďalšia karta
      const tabsAtBlock = tabSeq;
      await wait(400);
      assert.equal(tabSeq, tabsAtBlock, `${name}: po zákaze sa nesmie otvoriť ďalšia karta`);
      assert.equal(blocks().length, expectBlocks);
      assert.equal(blocks()[0].data.status, 401);
    } else {
      await until(() => tabSeq >= expectOkUploadsAfterEpisode && odds().length >= 2, 12000,
        () => `${name}: expected recovery on episode ${expectOkUploadsAfterEpisode}, tabs=${tabSeq}, odds=${odds().length}\n${out}`);
      assert.equal(blocks().length, 0, `${name}: nesmie poslať /__surebet_blocked pri 1/1 obnove`);
    }

    assert.ok((readyPollsByTarget.get('t-1') || 0) >= 2, `${name}: main.mjs musel čakať na readyState === 'complete'`);
    assert.equal(contexts.get('ctx-1')?.closed, true, `${name}: izolovaný kontext 1 sa musel po expirácii zavrieť`);
    assert.ok(!out.includes(CANARY_JSESSION), `${name}: JSESSIONID sa nesmie nikdy objaviť v logoch`);
    const savedRaw = fs.readFileSync(path.join(dir, 'tipsport-state.json'), 'utf8');
    assert.ok(!savedRaw.includes(CANARY_JSESSION), `${name}: JSESSIONID sa nesmie nikdy uložiť do tipsport-state.json`);
    return {out, tabSeq, contexts, blocks: blocks(), odds: odds(), saved: JSON.parse(savedRaw)};
  } finally {
    if (app && app.exitCode === null) {
      app.kill('SIGKILL');
      await once(app, 'exit').catch(() => {});
    }
    cdpServer.close();
    apiServer.close();
    fs.rmSync(dir, {recursive: true, force: true});
  }
}

// 2a. Live incident replay: Ep1 (OK -> 401 SESSION_DOES_NOT_EXIST) -> Ep2 (401 SESSION_DOES_NOT_EXIST, 1/1 retry) -> Ep3 (200 OK!)
{
  const res = await runTipsportLoopScenario({
    name: 'recover-1-of-1',
    episodeReplies: {
      1: idx => (idx === 0 ? {s: 200, t: V2_OK_JSON, retry: null} : EXPIRED_401),
      2: () => EXPIRED_401,
      3: () => ({s: 200, t: V2_OK_JSON, retry: null}),
    },
    expectBlocks: 0,
    expectOkUploadsAfterEpisode: 3,
  });
  assert.equal(res.contexts.get('ctx-2')?.closed, true, 'kontext 2 sa zavrel pred otvorením kontextu 3');
  assert.match(res.out, /1\/1 opakovanie/, 'log jasne odlišuje 1/1 obnovu čerstvej karty');
  assert.ok(res.saved.session_rotation_retry?.for_expired_at > 0);
}

// 2b. Fail-closed: Ep1 expires -> Ep2 uses 1/1 retry -> Ep3 ALSO 401 SESSION_DOES_NOT_EXIST -> immediate ACCESS-STOP!
{
  const res = await runTipsportLoopScenario({
    name: 'fail-closed-2nd-fresh-401',
    episodeReplies: {
      1: idx => (idx === 0 ? {s: 200, t: V2_OK_JSON, retry: null} : EXPIRED_401),
      2: () => EXPIRED_401,
      3: () => EXPIRED_401,
    },
    expectBlocks: 1,
    expectMaxEpisodes: 3,
  });
  assert.equal(res.tabSeq, 3, 'presne 3 epizódy: pôvodná + 1/1 obnova + 2. čerstvá karta fail-closed');
  assert.equal(res.saved.last_denial?.status, 401);
  assert.equal(res.saved.last_denial?.error_code, 'SESSION_DOES_NOT_EXIST');
}

// 2c. Immediate fail-closed: Ep1 expires -> Ep2 gets non-SESSION_DOES_NOT_EXIST 401 -> immediate ACCESS-STOP on Ep2!
{
  const res = await runTipsportLoopScenario({
    name: 'fail-closed-non-session-401',
    episodeReplies: {
      1: idx => (idx === 0 ? {s: 200, t: V2_OK_JSON, retry: null} : EXPIRED_401),
      2: () => UNAUTH_401,
    },
    expectBlocks: 1,
    expectMaxEpisodes: 2,
  });
  assert.equal(res.tabSeq, 2, 'iný 401 okamžite zastaví na 2. epizóde bez 1/1 opakovania');
  assert.equal(res.saved.last_denial?.status, 401);
  assert.equal(res.saved.last_denial?.error_code, 'UNAUTHORIZED');
}

// 2d. Anti-loop regression: tab unexpectedly closes during settleMs -> must throw into catch + apply tipsportRetries backoff (NOT tight-loop!)
{
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tipsport-loop-tabdrop-'));
  let ctxSeq = 0, tabSeq = 0;
  const targets = new Map();
  const pageSockets = new Map();
  const sleepDurations = [];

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
      const id = decodeURIComponent(req.url.slice('/json/close/'.length));
      targets.delete(id);
      for (const s of pageSockets.get(id) || []) s.close();
      return res.end('Target is closing');
    }
    res.writeHead(404).end();
  });

  cdpServer.on('upgrade', (req, socket) => {
    const accept = crypto.createHash('sha1').update(String(req.headers['sec-websocket-key'] || '') + WS_MAGIC).digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
      'Upgrade: websocket\r\n' +
      'Connection: Upgrade\r\n' +
      `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );
    const port = cdpServer.address().port;
    if (req.url === '/devtools/browser/1') {
      const ws = attachWs(socket, raw => {
        const m = JSON.parse(raw);
        if (m.method === 'Target.createBrowserContext') return ws.send({id: m.id, result: {browserContextId: 'ctx-' + ++ctxSeq}});
        if (m.method === 'Target.createTarget') {
          const id = 't-' + ++tabSeq;
          targets.set(id, {
            id, type: 'page', browserContextId: m.params?.browserContextId || null,
            webSocketDebuggerUrl: `ws://127.0.0.1:${port}/devtools/page/${id}`,
          });
          return ws.send({id: m.id, result: {targetId: id}});
        }
        if (m.method === 'Browser.getWindowForTarget') return ws.send({id: m.id, result: {windowId: 1}});
        return ws.send({id: m.id, result: {}});
      });
      return;
    }
    const tid = decodeURIComponent(req.url.slice('/devtools/page/'.length));
    const list = pageSockets.get(tid) || new Set();
    pageSockets.set(tid, list);
    const ws = attachWs(socket, raw => {
      const m = JSON.parse(raw);
      if (m.method === 'Page.getFrameTree') return ws.send({id: m.id, result: {frameTree: {frame: {id: 'frame-1'}}}});
      if (m.method === 'Target.getTargets') return ws.send({id: m.id, result: {targetInfos: []}});
      if (m.method === 'Page.navigate') {
        if (m.params?.url && m.params.url !== 'about:blank') {
          ws.send({
            method: 'Fetch.requestPaused',
            params: {requestId: 'doc-' + tid, responseStatusCode: 200, resourceType: 'Document', frameId: 'frame-1', responseHeaders: []},
          });
        }
        return ws.send({id: m.id, result: {}});
      }
      if (m.method === 'Network.getCookies') {
        ws.send({id: m.id, result: {cookies: [{name: 'JSESSIONID', value: CANARY_JSESSION, expires: -1}]}});
        // Okamžite po vydaní cookies (počas settleMs v waitTipsportSessionReady) Chrome kartu zatvorí!
        setTimeout(() => { targets.delete(tid); ws.close(); }, 5);
        return;
      }
      if (m.method === 'Runtime.evaluate') {
        const expr = String(m.params?.expression || '');
        if (expr.includes('document.readyState')) return ws.send({id: m.id, result: {result: {value: true}}});
        if (expr.includes('just a moment')) return ws.send({id: m.id, result: {result: {value: false}}});
        return ws.send({id: m.id, result: {result: {value: {s: 200, t: V2_OK_JSON, retry: null}}}});
      }
      return ws.send({id: m.id, result: {}});
    }, () => { list.delete(ws); });
    list.add(ws);
  });

  const apiServer = http.createServer((req, res) => {
    res.setHeader('Content-Type', 'application/json');
    if (req.url.startsWith('/api/ingest-wanted')) {
      return res.end(JSON.stringify({at: Date.now() / 1000, disabled: [], wanted: {tipsport: []}, hot: {tipsport: []}, detail: {tipsport: []}}));
    }
    if (req.url === '/api/ingest-verify') return res.end(JSON.stringify({by_site: {tipsport: []}}));
    res.end(JSON.stringify({ok: true}));
  });

  let app = null, out = '';
  try {
    await once(cdpServer.listen(0, '127.0.0.1'), 'listening');
    await once(apiServer.listen(0, '127.0.0.1'), 'listening');
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({sites: ['tipsport']}));
    fs.writeFileSync(path.join(dir, 'bookmakers.json'), JSON.stringify({
      schema: 'surebet-bookmakers-config/1',
      bookmakers: {tipsport: {enabled: true, desired_max_rps: 10, initial_rps: 10, workers: 1}},
    }));
    fs.writeFileSync(path.join(dir, 'proxies.json'), JSON.stringify({
      bookmakers: {tipsport: {enabled: false, mode: 'direct'}},
    }));
    const preload = `
      const origInterval = globalThis.setInterval;
      globalThis.setInterval = (fn, ms, ...args) => origInterval(fn, ms >= 1000 ? 100 : ms, ...args);
      const origSetTimeout = globalThis.setTimeout;
      globalThis.setTimeout = (fn, ms, ...args) => {
        const isBackoff = ms === 10000 || ms === 20000 || ms === 40000;
        const wrapped = isBackoff ? (...a) => { console.log('BACKOFF_MS:' + ms); return fn(...a); } : fn;
        return origSetTimeout(wrapped, ms === 60000 ? 60000 : (isBackoff ? 80 : (ms >= 100 ? 15 : ms)), ...args);
      };
    `;
    app = spawn(process.execPath, ['--input-type=module', '-e', preload + "await import('./main.mjs');"], {
      cwd: import.meta.dirname,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: {
        PATH: process.env.PATH,
        SUREBET_SERVER: `http://127.0.0.1:${apiServer.address().port}`,
        SUREBET_TOKEN: 'loopback-test',
        SUREBET_CDP_PORT: String(cdpServer.address().port),
        SUREBET_CONFIG: path.join(dir, 'config.json'),
        SUREBET_BOOKMAKERS_CONFIG: path.join(dir, 'bookmakers.json'),
        SUREBET_PROXIES_FILE: path.join(dir, 'proxies.json'),
        SUREBET_DATA_DIR: dir,
        SUREBET_REQUIRE_PLAN: '1',
      },
    });
    app.stdout.on('data', d => {
      const s = String(d);
      out += s;
      for (const m of s.matchAll(/BACKOFF_MS:(\d+)/g)) sleepDurations.push(Number(m[1]));
    });
    app.stderr.on('data', d => { out += d; });

    await until(() => sleepDurations.length >= 2, 10000, () => `expected exponential backoff on tab close, got ${sleepDurations}\n${out}`);
    assert.deepEqual(sleepDurations.slice(0, 2), [10000, 20000], 'zatvorenie karty počas settleMs musí rásť exponenciálne 10s -> 20s');
    assert.match(out, /karta sa zatvorila počas inicializácie/);
  } finally {
    if (app && app.exitCode === null) {
      app.kill('SIGKILL');
      await once(app, 'exit').catch(() => {});
    }
    cdpServer.close();
    apiServer.close();
    fs.rmSync(dir, {recursive: true, force: true});
  }
}

console.log('tipsport-main-session: všetky loopback testy bootstrapu a 1/1 obnovy relácie v main.mjs prešli');
