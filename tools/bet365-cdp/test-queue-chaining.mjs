// Deterministické testy reťazenia fronty (queue.mjs) a main.mjs upload/receipt wiring (bez Chrome a bez siete).
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import {createQueue} from './queue.mjs';

// 1) Úspešný batch okamžite reťazí ďalší batch bez čakania na 250 ms setInterval.
{
  const batches = [];
  const q = createQueue({
    api: async (_path, init) => {
      const items = JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items;
      batches.push(items.map(i => i.n));
      return {ok: true, status: 200, json: async () => ({ok: true, accepted: items.length, rejected_indices: []})};
    },
    now: () => 1000,
    size: 3,
    keep: 50,
  });
  for (let i = 1; i <= 8; i++) q.up.queue.push({n: i});
  const t0 = Date.now();
  await q.flush();
  // Reťazenie cez setImmediate vyprázdni zvyšné 2 dávky v ráde milisekúnd (bez 250 ms intervalu).
  while (q.up.queue.length || q.up.busy) await new Promise(r => setImmediate(r));
  const elapsedMs = Date.now() - t0;
  assert.deepEqual(batches, [[1, 2, 3], [4, 5, 6], [7, 8]], 'všetky 3 dávky sa zreťazili automaticky');
  assert.ok(elapsedMs < 150, `zreťazenie nesmie čakať 250 ms interval (${elapsedMs} ms)`);
  assert.equal(q.up.bytes, 0);
}

// 2) Súbežný receipt(item) zaradený počas busy flushu dostane potvrdenie hneď po dobehnutí prvej dávky.
{
  let releaseFirst;
  let calls = 0;
  const q = createQueue({
    api: async (_path, init) => {
      const items = JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items;
      calls++;
      if (calls === 1) {
        await new Promise(r => { releaseFirst = r; });
        return {ok: true, status: 200};
      }
      return {ok: true, status: 200, json: async () => ({ok: true, accepted: items.length, rejected_indices: []})};
    },
    now: () => 1000,
    size: 30,
  });
  q.up.queue.push({n: 1});
  const first = q.flush();
  const t0 = Date.now();
  const receiptP = q.receipt({n: 2, verify: true});
  releaseFirst();
  await first;
  const ok = await receiptP;
  const elapsedMs = Date.now() - t0;
  assert.equal(ok, true, 'receipt sa doručí zreťazenou druhou dávkou');
  assert.equal(calls, 2);
  assert.ok(elapsedMs < 150, `receipt nesmie čakať 250 ms na setInterval (${elapsedMs} ms)`);
}

// 3) Chyba brány (HTTP 500 alebo sieťová chyba) NESMIE reťaziť v tesnej slučke – nechá retry na interval.
{
  for (const errResp of [{ok: false, status: 500}, new Error('ECONNREFUSED')]) {
    let calls = 0;
    const q = createQueue({
      api: async () => {
        calls++;
        if (errResp instanceof Error) throw errResp;
        return errResp;
      },
      now: () => 1000,
      size: 2,
    });
    q.up.queue.push({n: 1}, {n: 2}, {n: 3});
    await q.flush();
    await new Promise(r => setTimeout(r, 30));
    assert.equal(calls, 1, 'chyba brány nesmie reťaziť v tesnej slučke');
    assert.equal(q.up.queue.length, 3, 'všetky položky ostanú vo fronte na intervalové opakovanie');
  }
}

// 3b) HTTP 503 exponenciálny backoff (500..4000 ms), per-code counters a priority C4 receipt bypass.
{
  let nowMs = 10000;
  let calls = 0;
  let status = 503;
  const said = [];
  const q = createQueue({
    api: async (_path, init) => {
      calls++;
      if (status !== 200) return {ok: false, status};
      const items = JSON.parse(zlib.gunzipSync(init.body).toString('utf8')).items;
      return {ok: true, status: 200, json: async () => ({ok: true, accepted: items.length, rejected_indices: []})};
    },
    now: () => nowMs / 1000,
    clockMs: () => nowMs,
    say: msg => said.push(msg),
    size: 2,
  });
  q.up.queue.push({n: 1});
  await q.flush();
  assert.equal(calls, 1);
  assert.equal(q.up.error, 'HTTP 503');
  assert.deepEqual(q.up.errorsByCode, {'HTTP 503': 1});
  assert.equal(said.length, 1);
  assert.ok(said[0].includes('HTTP 503'), said[0]);
  // Before 500 ms backoff expires, bulk flush skips without retrying.
  nowMs += 400;
  await q.flush();
  assert.equal(calls, 1, 'HTTP 503 nesmie búšiť každých 250 ms');
  // Priority C4 receipt bypasses bulk 503 backoff immediately.
  status = 200;
  const okReceipt = await q.receipt({n: 99, verify: true});
  assert.equal(okReceipt, true);
  await new Promise(r => setImmediate(r));
  assert.equal(calls, 2, 'C4 receipt smie obísť bulk 503 backoff');
  assert.equal(q.up.error, '');
  assert.deepEqual(q.up.errorsByCode, {'HTTP 503': 1}, 'per-code counter ostáva po zotavení');
  // Drain remaining bulk item immediately (backoff reset on success).
  await q.flush();
  assert.equal(calls, 3);
  assert.equal(q.up.queue.length, 0);
  // TimeoutError/AbortError tracked distinctly as 'timeout'.
  const qt = createQueue({
    api: async () => { const e = new Error('aborted'); e.name = 'TimeoutError'; throw e; },
    now: () => 1000,
    size: 2,
  });
  qt.up.queue.push({n: 1});
  await qt.flush();
  assert.equal(qt.up.error, 'timeout');
  assert.deepEqual(qt.up.errorsByCode, {timeout: 1});
}

// 4) isStopped() zastaví reťazenie pri shutdown-e.
{
  let stopped = false, calls = 0;
  const q = createQueue({
    api: async () => { calls++; stopped = true; return {ok: true, status: 200}; },
    now: () => 1000,
    size: 1,
    isStopped: () => stopped,
  });
  q.up.queue.push({n: 1}, {n: 2});
  await q.flush();
  await new Promise(r => setTimeout(r, 20));
  assert.equal(calls, 1, 'isStopped() zastaví reťazenie ďalších dávok');
  assert.equal(q.up.queue.length, 1);
}

// 5) main.mjs wiring: wantReceipt, upload(item, opts), stakeUpload R17b lease/generation fencing + opts threading,
//    a Tipsport 500 ms verify poll interval.
{
  const src = fs.readFileSync(new URL('./main.mjs', import.meta.url), 'utf8');
  assert.ok(src.includes('setInterval(loadVerify, 500)'), 'Tipsport lokálny loadVerify poll musí byť 500 ms');
  assert.ok(!src.includes("item.url.includes('/boxes/extended/sport-event-id?')"),
    'main.mjs nesmie vynucovať waitForReceipt=true pre každý bežný detail Niké');
  assert.ok(src.includes('upload: (item, opts) => stakeUpload(item, lease, opts)'),
    'StakeCollector musí prenášať opts do stakeUpload(item, lease, opts)');

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'main-wiring-'));
  const received = [];
  const api = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    if (req.url === '/api/ingest') {
      const raw = req.headers['x-gzip'] === '1'
        ? zlib.gunzipSync(Buffer.concat(chunks)).toString('utf8')
        : Buffer.concat(chunks).toString('utf8');
      const {items = []} = JSON.parse(raw || '{}');
      received.push(...items);
      res.setHeader('Content-Type', 'application/json');
      return res.end(JSON.stringify({ok: true, accepted: items.length, rejected_indices: []}));
    }
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ok: true}));
  });
  let childOut = '';
  try {
    await once(api.listen(0, '127.0.0.1'), 'listening');
    fs.writeFileSync(path.join(dir, 'config.json'), JSON.stringify({sites: ['nike', 'stake', 'synottip']}));
    const script = `
      import assert from 'node:assert/strict';
      const {wantReceipt, upload, stakeUpload} = await import('./main.mjs');
      assert.equal(wantReceipt(true), true);
      assert.equal(wantReceipt({waitForReceipt: true}), true);
      assert.equal(wantReceipt(false), false);
      assert.equal(wantReceipt(undefined), false);
      assert.equal(wantReceipt({waitForReceipt: false}), false);

      // upload() prijíma boolean aj {waitForReceipt: true} a vracia true po 200 JSON potvrdení.
      assert.equal(await upload({url: 'https://sport.synottip.sk/WebServices/Api/SportsBettingService.svc/GetWebStandardEventExt', data: {ReturnValue: 'x'}, captured_at: 1000}, {waitForReceipt: true}), true);
      assert.equal(await upload({url: 'https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=1', data: {}, captured_at: 1000}, true), true);
      // Asynchrónny upload bez waitForReceipt nevracia receipt boolean true.
      const asyncRes = await upload({url: 'https://www.nike.sk/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=2', data: {}, captured_at: 1000});
      assert.notEqual(asyncRes, true);

      // R17b ochrana: stakeUpload bez platného lease/generácie ODMIETNE kurzovú položku (vráti false, nič neodošle).
      const staleOk = await stakeUpload(
        {url: 'https://stake.com/_api/v1/graphql', body: 'soccer|a/b|v', data: {fx: []}, captured_at: 1000},
        {serverGen: 99},
        {waitForReceipt: true},
      );
      assert.equal(staleOk, false, 'stale lease bez aktívnej generácie musí vrátiť false a neodoslať kurzy');
      // Ne-kurzový stavový marker prejde s opts (waitForReceipt: true) na upload().
      const stateOk = await stakeUpload(
        {url: 'https://stake.com/__surebet_state', body: null, data: {ok: true}, captured_at: 1000},
        null,
        {waitForReceipt: true},
      );
      assert.equal(stateOk, true, 'stakeUpload musí preniesť {waitForReceipt: true} do upload()');
      process.stdout.write('MAIN_WIRING_OK\\n');
    `;
    const child = spawn(process.execPath, ['--input-type=module', '-e', script], {
      stdio: ['ignore', 'pipe', 'pipe'],
      cwd: import.meta.dirname,
      env: {
        PATH: process.env.PATH,
        SUREBET_MAIN_NO_AUTOSTART: '1',
        SUREBET_SERVER: `http://127.0.0.1:${api.address().port}`,
        SUREBET_TOKEN: 'local-test',
        SUREBET_CDP_PORT: '9222',
        SUREBET_CONFIG: path.join(dir, 'config.json'),
        SUREBET_DATA_DIR: dir,
      },
    });
    for (const s of [child.stdout, child.stderr]) s.on('data', b => { childOut += b.toString('utf8'); });
    const [code] = await once(child, 'exit');
    assert.equal(code, 0, 'main wiring test zlyhal:\n' + childOut);
    assert.ok(childOut.includes('MAIN_WIRING_OK'), childOut);
    assert.ok(!received.some(i => String(i.url || '').includes('stake.com/_api/v1/graphql')),
      'odmietnutý stale Stake kurz sa nesmel dostať na /api/ingest');
    assert.ok(received.some(i => String(i.url || '').includes('stake.com/__surebet_state')),
      'stavový marker s waitForReceipt dorazil na /api/ingest');
  } finally {
    api.closeAllConnections?.();
    api.close();
    fs.rmSync(dir, {recursive: true, force: true, maxRetries: 5});
  }
}

console.log('test-queue-chaining: OK');
