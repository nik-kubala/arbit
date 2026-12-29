// Loopback testy životného cyklu Niké a upratovania ownTab/browserSession v main.mjs (bez siete a bez Chrome).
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

function encodeWsFrame(text) {
  const payload = Buffer.from(text, 'utf8');
  if (payload.length < 126) {
    return Buffer.concat([Buffer.from([0x81, payload.length]), payload]);
  }
  const hdr = Buffer.alloc(4);
  hdr[0] = 0x81;
  hdr[1] = 126;
  hdr.writeUInt16BE(payload.length, 2);
  return Buffer.concat([hdr, payload]);
}

function attachWs(socket, onMessage, onClose) {
  let buf = Buffer.alloc(0);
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
      if (opcode === 0x8) {
        try { socket.end(); } catch (_) {}
        return;
      }
      if (opcode === 0x1 || opcode === 0x2) onMessage(payload.toString('utf8'));
    }
  });
  socket.on('close', () => { if (onClose) onClose(); });
  return {
    send(obj) {
      if (!socket.destroyed) socket.write(encodeWsFrame(JSON.stringify(obj)));
    },
    close() {
      try { socket.end(); } catch (_) {}
    },
  };
}

function createFakeCdp() {
  let ctxSeq = 0, tabSeq = 0;
  const contexts = new Map();
  const targets = new Map();
  const closedTargets = [];
  const pageSockets = new Map();
  const methodsByTarget = new Map();
  let failOnceOn = new Map(); // method -> count | 'error' | 'reject_ws'

  const server = http.createServer((req, res) => {
    const port = server.address().port;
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
      closedTargets.push(id);
      for (const s of pageSockets.get(id) || []) s.close();
      return res.end('Target is closing');
    }
    res.writeHead(404).end();
  });

  server.on('upgrade', (req, socket) => {
    const accept = crypto.createHash('sha1').update(String(req.headers['sec-websocket-key'] || '') + WS_MAGIC).digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
      'Upgrade: websocket\r\n' +
      'Connection: Upgrade\r\n' +
      `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );
    const port = server.address().port;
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
          const id = 't-' + ++tabSeq;
          targets.set(id, {
            id,
            type: 'page',
            browserContextId: m.params?.browserContextId || null,
            webSocketDebuggerUrl: `ws://127.0.0.1:${port}/devtools/page/${id}`,
          });
          return ws.send({id: m.id, result: {targetId: id}});
        }
        if (m.method === 'Browser.getWindowForTarget') return ws.send({id: m.id, result: {windowId: 1}});
        return ws.send({id: m.id, result: {}});
      }, () => {
        if (ownCtx) ownCtx.closed = true;
      });
      return;
    }
    const tid = decodeURIComponent(req.url.slice('/devtools/page/'.length));
    if (failOnceOn.get('ws_handshake:' + tid)) {
      failOnceOn.delete('ws_handshake:' + tid);
      socket.destroy();
      return;
    }
    const list = pageSockets.get(tid) || new Set();
    pageSockets.set(tid, list);
    const ws = attachWs(socket, raw => {
      const m = JSON.parse(raw);
      const calls = methodsByTarget.get(tid) || [];
      calls.push(m.method);
      methodsByTarget.set(tid, calls);

      const rule = failOnceOn.get(`${tid}:${m.method}`) || failOnceOn.get(`*:${m.method}`);
      if (rule) {
        failOnceOn.delete(`${tid}:${m.method}`);
        failOnceOn.delete(`*:${m.method}`);
        return ws.send({id: m.id, error: {message: String(rule)}});
      }
      if (m.method === 'Page.getFrameTree') {
        return ws.send({id: m.id, result: {frameTree: {frame: {id: 'frame-1'}}}});
      }
      if (m.method === 'Target.getTargets') {
        return ws.send({id: m.id, result: {targetInfos: []}});
      }
      if (m.method === 'Page.navigate') {
        if (m.params?.url && m.params.url !== 'about:blank') {
          ws.send({
            method: 'Fetch.requestPaused',
            params: {
              requestId: 'doc-' + tid,
              responseStatusCode: 200,
              resourceType: 'Document',
              frameId: 'frame-1',
              responseHeaders: [],
            },
          });
        }
        return ws.send({id: m.id, result: {}});
      }
      if (m.method === 'Runtime.evaluate') {
        const expr = String(m.params?.expression || '');
        if (expr === 'location.origin') {
          return ws.send({id: m.id, result: {result: {value: 'https://www.nike.sk'}}});
        }
        if (expr.includes('just a moment')) {
          return ws.send({id: m.id, result: {result: {value: false}}});
        }
        return ws.send({
          id: m.id,
          result: {
            result: {
              value: JSON.stringify({
                s: 200,
                t: JSON.stringify({menu: {items: []}, sportEvents: [], markets: [], bets: [], hasMoreBets: false}),
              }),
            },
          },
        });
      }
      return ws.send({id: m.id, result: {}});
    }, () => {
      list.delete(ws);
    });
    list.add(ws);
  });

  return {
    server,
    contexts,
    targets,
    closedTargets,
    methodsByTarget,
    failNext(key, msg) { failOnceOn.set(key, msg); },
    nextTargetSeq() { return tabSeq + 1; },
  };
}

async function until(fn, timeoutMs = 15000, msg = 'timed out') {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (fn()) return;
    await wait(50);
  }
  throw new Error(typeof msg === 'function' ? msg() : msg);
}

// ------------------------------------------------------------------ Test 1: real siteLoop
// #13 ownTabRaw cleanup na prvej neúspešnej príprave karty + #7 obnova Niké po rýchlom
// disable+enable / sites resume (generation_claimed.nike === false) + ochrana pred vytlačením
{
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'main-nike-lifecycle-'));
  const cdp = createFakeCdp();
  const claims = [];
  const uploads = [];
  const state = {nikeGen: 0, nikeClaimed: false, disabled: []};
  const api = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const bodyText = Buffer.concat(chunks).toString('utf8');
    if (req.url.startsWith('/api/ingest-wanted')) {
      res.setHeader('Content-Type', 'application/json');
      return res.end(JSON.stringify({
        at: Date.now() / 1000,
        disabled: state.disabled,
        wanted: {nike: []},
        hot: {nike: []},
        detail: {nike: []},
        generation: {nike: state.nikeGen},
        generation_claimed: {nike: state.nikeClaimed},
      }));
    }
    if (req.url === '/api/ingest-nike-generation') {
      const payload = JSON.parse(bodyText || '{}');
      res.setHeader('Content-Type', 'application/json');
      // Presne ako gateway.py:315 – Niké pri zhode previous === cur rotuje generáciu priamo.
      if (payload.previous === state.nikeGen) {
        state.nikeGen = payload.previous + 1;
        state.nikeClaimed = true;
        claims.push({...payload, generation: state.nikeGen, ok: true});
        return res.end(JSON.stringify({ok: true, generation: state.nikeGen, advanced: true}));
      }
      claims.push({...payload, generation: state.nikeGen, ok: false});
      res.writeHead(409);
      return res.end(JSON.stringify({ok: false, error: 'conflict', generation: state.nikeGen}));
    }
    if (req.url === '/api/ingest') {
      const raw = req.headers['x-gzip'] === '1' ? gunzipSync(Buffer.concat(chunks)).toString('utf8') : bodyText;
      const {items = []} = JSON.parse(raw || '{}');
      uploads.push(...items);
      return res.end(JSON.stringify({ok: true, accepted: items.length}));
    }
    res.end(JSON.stringify({ok: true}));
  });

  let app = null, output = '';
  try {
    await once(cdp.server.listen(0, '127.0.0.1'), 'listening');
    await once(api.listen(0, '127.0.0.1'), 'listening');
    // Prvé otvorenie karty (t-1) zlyhá počas tab.prepare -> t-1 aj ctx-1 sa musia zavrieť!
    cdp.failNext('t-1:Emulation.setScriptExecutionDisabled', 'injected prepare failure');

    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({sites: ['nike']}));
    fs.writeFileSync(path.join(dir, 'nike-state.json'), JSON.stringify({}));
    const preload = `
      const origInterval = globalThis.setInterval;
      globalThis.setInterval = (fn, ms, ...args) => origInterval(fn, ms === 1000 || ms === 30000 ? 100 : ms, ...args);
      const origSetTimeout = globalThis.setTimeout;
      globalThis.setTimeout = (fn, ms, ...args) => origSetTimeout(fn, ms === 5000 ? 150 : ms, ...args);
    `;
    app = spawn(process.execPath, ['--input-type=module', '-e', preload + "await import('./main.mjs');"], {
      stdio: ['ignore', 'pipe', 'pipe'],
      cwd: import.meta.dirname,
      env: {
        PATH: process.env.PATH,
        SUREBET_SERVER: `http://127.0.0.1:${api.address().port}`,
        SUREBET_TOKEN: 'local-test',
        SUREBET_CDP_PORT: String(cdp.server.address().port),
        SUREBET_CONFIG: path.join(dir, 'config.json'),
        SUREBET_DATA_DIR: dir,
        SUREBET_REQUIRE_PLAN: '1',
      },
    });
    for (const s of [app.stdout, app.stderr]) s.on('data', b => { output += b.toString('utf8'); });

    // Počkať na prvý neúspech (t-1 vytvorená) a následnú úspešnú generáciu 2 na t-2
    await until(() => claims.length >= 2 && cdp.contexts.size >= 2, 12000,
      () => `t-1 a t-2 sa neotvorili (claims=${JSON.stringify(claims)}, contexts=${cdp.contexts.size}):\n` + output);
    assert.ok(cdp.closedTargets.includes('t-1'), 'zlyhaná karta t-1 sa musí zavrieť:\n' + output);
    assert.equal(cdp.contexts.get('ctx-1')?.closed, true, 'browserSession ctx-1 izolovanej karty sa pri chybe nesmie nechať visieť:\n' + output);
    assert.equal(claims[0].previous, 0);
    await until(() => uploads.some(u => u.url?.endsWith('/__surebet_traffic') && u.generation === 2), 12000,
      () => 'chýba __surebet_traffic pre generáciu 2:\n' + output);

    // #7a: Rýchle disable+enable / sites resume bez pozorovania disabled v pláne:
    // generácia na bráne stúpne na 3 a je NEUDELENÁ (generation_claimed.nike === false).
    state.nikeGen = 3;
    state.nikeClaimed = false;
    await until(() => claims.some(c => c.ok && c.previous === 3), 12000,
      () => `Niké zostala zaseknutá po disable+enable/resume (claims=${JSON.stringify(claims)}):\n` + output);
    assert.equal(state.nikeGen, 4);
    await until(() => uploads.some(u => u.url?.endsWith('/__surebet_traffic') && u.generation === 4), 12000,
      () => 'metered(name, tab, generation) neposunul generation na 4 v __surebet_traffic:\n' + output);

    // #7b: Vytlačenie iným živým producentom (generation_claimed.nike === true): NESMIE kradnúť generáciu!
    const countBefore = claims.length;
    state.nikeGen = 5;
    state.nikeClaimed = true;
    await wait(1200);
    assert.equal(claims.length, countBefore, 'vytlačená Niké nesmie nárokovať cudziu udelenú generáciu:\n' + output);
  } finally {
    if (app && app.exitCode === null && !app.signalCode) {
      app.kill('SIGKILL');
      await once(app, 'exit').catch(() => {});
    }
    cdp.server.closeAllConnections?.();
    cdp.server.close();
    api.closeAllConnections?.();
    api.close();
    fs.rmSync(dir, {recursive: true, force: true, maxRetries: 5});
  }
}

// ------------------------------------------------------------------ Test 2: direct ownTab cleanup & metered(generation)
// #13 všetky chybové miesta v ownTabRaw (Session.open, prepare, attachProxyAuth, ledger.attach) + metered(generation)
{
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'main-owntab-'));
  const cdp = createFakeCdp();
  const api = http.createServer((req, res) => res.end(JSON.stringify({ok: true})));
  let childOut = '';
  try {
    await once(cdp.server.listen(0, '127.0.0.1'), 'listening');
    await once(api.listen(0, '127.0.0.1'), 'listening');
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({sites: ['nike']}));

    const testScript = `
      import assert from 'node:assert/strict';
      const {ownTab, METERS, closeOwnTarget, sampleBudget} = await import('./main.mjs');
      const {NikeCollector} = await import('./nike.mjs');
      const now = () => 1000;
      const deps = {now, plan: () => ({}), networkPaced: true, upload: async () => {},
        evalAsync: async () => ({s: 200, t: JSON.stringify({sportEvents: [], bets: [], markets: []})})};
      const holder = {connected: true, generation: 7, collector: new NikeCollector({...deps, generation: 7})};
      const sample = () => sampleBudget('nike', holder, now).empty_details;
      await holder.collector.detail('77');
      assert.equal(sample()?.current?.total, 1);
      assert.equal('empty_details' in sampleBudget('fortuna', holder, now), false);
      holder.generation = 8;
      assert.equal(sample(), null);
      holder.collector = new NikeCollector({...deps, generation: 8});
      assert.equal(sample().current.total, 0);
      assert.equal(sample().previous, null);
      holder.connected = false;
      assert.equal(sample(), null);
      holder.collector = null;
      assert.equal(sample(), null);

      // 1. Session.open() zlyhanie (pred vytvorením Tab)
      await assert.rejects(() => ownTab('nike'));
      // 2. Tab.prepare() zlyhanie
      await assert.rejects(() => ownTab('nike'));
      // 3. attachProxyAuth (Fetch.enable) zlyhanie (vyžaduje permit/auth aby sa Fetch.enable zavolal)
      await assert.rejects(() => ownTab('nike', async () => true));
      // 4. ledger.attach() zlyhanie (prázdny FrameTree -> incomplete -> not_ready)
      const {ResourceLedger} = await import('./resource-ledger.mjs');
      await assert.rejects(() => ownTab('nike', async () => true, new ResourceLedger(), 'https://www.nike.sk'));
      // 5. Úspešný ownTab s generation prenesie generáciu do metered()
      const tab = await ownTab('nike', null, null, null, 7);
      assert.equal(METERS.get('nike')?.generation, 7, 'ownTab musí preniesť generation do metered()');
      const tab2 = await ownTab('nike', null, null, null, 8);
      assert.equal(METERS.get('nike')?.generation, 8, 'nová generation musí otočiť meter');
      await closeOwnTarget(tab);
      await closeOwnTarget(tab2);
      try { tab.s.close(); } catch (_) {}
      try { tab2.s.close(); } catch (_) {}
      process.stdout.write('DIRECT_OWNTAB_OK\\n');
    `;
    cdp.failNext('ws_handshake:t-1', '1');
    cdp.failNext('t-2:Emulation.setScriptExecutionDisabled', 'prepare-boom');
    cdp.failNext('t-3:Fetch.enable', 'fetch-boom');
    cdp.failNext('t-4:Page.getFrameTree', 'frametree-boom');

    const child = spawn(process.execPath, ['--input-type=module', '-e', testScript], {
      stdio: ['ignore', 'pipe', 'pipe'],
      cwd: import.meta.dirname,
      env: {
        PATH: process.env.PATH,
        SUREBET_MAIN_NO_AUTOSTART: '1',
        SUREBET_SERVER: `http://127.0.0.1:${api.address().port}`,
        SUREBET_TOKEN: 'local-test',
        SUREBET_CDP_PORT: String(cdp.server.address().port),
        SUREBET_CONFIG: path.join(dir, 'config.json'),
        SUREBET_DATA_DIR: dir,
      },
    });
    for (const s of [child.stdout, child.stderr]) s.on('data', b => { childOut += b.toString('utf8'); });
    const [code] = await once(child, 'exit');
    assert.equal(code, 0, 'Priamy ownTab test zlyhal:\n' + childOut);
    assert.ok(childOut.includes('DIRECT_OWNTAB_OK'), childOut);
    for (const [tid, ctxId] of [['t-1', 'ctx-1'], ['t-2', 'ctx-2'], ['t-3', 'ctx-3'], ['t-4', 'ctx-4']]) {
      assert.ok(cdp.closedTargets.includes(tid), `karta ${tid} sa mala zavrieť po chybe`);
      assert.equal(cdp.contexts.get(ctxId)?.closed, true, `${ctxId} browserSession sa mala zavrieť po chybe ${tid}`);
    }
  } finally {
    cdp.server.closeAllConnections?.();
    cdp.server.close();
    api.closeAllConnections?.();
    api.close();
    fs.rmSync(dir, {recursive: true, force: true, maxRetries: 5});
  }
}

console.log('test-main-nike-lifecycle: OK (lifecycle recovery, displacement guard, browserSession cleanup, metered generation)');
