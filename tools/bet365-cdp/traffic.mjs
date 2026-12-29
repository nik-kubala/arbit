// Meranie prenosu vlastných kariet zberača cez CDP Network: len udalosti, ktoré Chrome o požiadavkách stránky
// posiela aj tak. Žiadne požiadavky navyše, telá sa nečítajú (getResponseBody sa nevolá, buffer DevTools je 0 B).
// Tvar `surebet-traffic/1` je spoločný s natívnymi zberačmi (surebet/ingestion/transport/http.py); počítadlá sú
// kumulatívne od štartu procesu (`epoch`), prírastky a históriu počíta Inspector.
//
// Čo sa meria (na kartu stránky, cieľ = page target):
//   rx       Network.loadingFinished.encodedDataLength = hlavičky + telo tak, ako prišli zo siete (pred dekompresiou;
//            bez TLS/QUIC réžie), plus hlavičky presmerovaní a čiastočné bajty zlyhaných požiadaviek,
//   body     súčet Network.dataReceived.dataLength = dekomprimované telo,
//   tx       odhad odoslanej požiadavky (riadok + hlavičky v tvare HTTP/1.1 + POST telo; HPACK/TLS sa nerieši),
//   ws_*     veľkosť správ WebSocketu (payload po prípadnej permessage-deflate dekompresii) + odhad hlavičky rámca,
//   cached   odpovede z pamäte/disku/service workera (bez sieťového prenosu).
// Nemeria sa: iné ciele (service worker, cross-site iframe v samostatnom procese), DNS/TCP/TLS réžia.
import crypto from 'node:crypto';

export const SCHEMA = 'surebet-traffic/1';
export const METHOD = 'cdp-network';
// Network.enable pre všetky vlastné karty: DevTools neuchováva telá (0 B), POST telo stačí do 64 KiB (odhad tx, token Tiposu).
export const NETWORK_PARAMS = {maxTotalBufferSize: 0, maxResourceBufferSize: 0, maxPostDataSize: 65536};
const MAX_ENDPOINTS = 24, MAX_PENDING = 2000, PENDING_SEC = 300;
const MAX_RESPONSES = 8192;
const API_TYPES = new Set(['Fetch', 'XHR', 'EventSource']);

const nonnegative = n => Number.isFinite(n) && n > 0 ? n : 0;
const headerBytes = h => Object.entries(h || {}).reduce((n, [k, v]) => n + k.length + String(v).length + 4, 0);
const utf8 = s => Buffer.byteLength(String(s || ''), 'utf8');
function hostOf(url) {
  try {
    const u = new URL(url);
    return /^(https?|wss?):$/.test(u.protocol) ? u.hostname.toLowerCase() : null;     // data:, blob:, chrome-extension: nie
  } catch (_) { return null; }
}
function requestBytes(r) {
  let path = '/';
  try { const u = new URL(r.url); path = u.pathname + u.search; } catch (_) {}
  const body = typeof r.postData === 'string' ? utf8(r.postData) : 0;
  return (r.method || 'GET').length + path.length + 12 + headerBytes(r.headers) + 2 + body;
}
// Payload rámca: text (opcode 1) v UTF-8, binárny (opcode 2) ako base64.
export function frameBytes(resp, masked) {
  const d = String((resp || {}).payloadData || '');
  const n = resp && resp.opcode === 2 ? Math.floor(d.length * 3 / 4) - (d.endsWith('==') ? 2 : d.endsWith('=') ? 1 : 0) : utf8(d);
  return n + 2 + (n > 65535 ? 8 : n > 125 ? 2 : 0) + (masked ? 4 : 0);
}

export function createMeter({site, now = () => Date.now() / 1000, epoch = crypto.randomBytes(6).toString('hex')}) {
  const since = now();
  const attached = new WeakSet(), responses = [];
  let cursor = 0, evictedUntil = -Infinity;
  function observe(status) {
    if (responses.length === MAX_RESPONSES) evictedUntil = Math.max(evictedUntil, responses[cursor].at);
    responses[cursor] = {at: now(), status};
    cursor = (cursor + 1) % MAX_RESPONSES;
  }
  // Local status only; never sum this rolling window across polls or generations.
  function httpWindow() {
    const at = now(), cutoff = at - 60, start = Math.max(since, cutoff);
    if (at < since || evictedUntil >= cutoff) return null;
    const sample = {pid: process.pid, since: start, at, responses: 0, http_403: 0, http_429: 0};
    for (const r of responses) {
      // A rollback before meter startup only invalidates the affected minute.
      if (r.at < cutoff) continue;
      if (r.at > at || r.at < since) return null;
      sample.responses++;
      if (r.status === 403) sample.http_403++;
      if (r.status === 429) sample.http_429++;
    }
    return sample.responses ? sample : null;
  }
  const c = {};
  const eps = new Map();
  const add = (key, k, amount) => {
    const v = nonnegative(amount);
    if (!v) return;
    c[k] = (c[k] || 0) + v;
    if (!key) return;
    let e = eps.get(key);
    if (!e) {
      if (eps.size >= MAX_ENDPOINTS) key = key.split(' ')[0] + ' other';
      e = eps.get(key);
      if (!e) { e = {}; eps.set(key, e); }
    }
    e[k] = (e[k] || 0) + v;
  };

  // Jedna CDP relácia = jedna karta; pri výmene karty sa pripojí nová relácia, počítadlá stránky pokračujú.
  function attach(s) {
    if (attached.has(s)) return;
    attached.add(s);
    const pending = new Map(), sockets = new Map();
    // Priame spojenie s page targetom: sessionId patrí child targetu, ktorý môže použiť rovnaké ID.
    // Bez platného CDP RequestId sa udalosti nedajú bezpečne spárovať.
    const onPage = (event, fn) => s.on(event, (p, sid) => {
      if (sid == null && typeof p?.requestId === 'string' && p.requestId.trim()) fn(p);
    });
    onPage('Network.requestWillBeSent', p => {
      const r = p.request || {};
      const prev = pending.get(p.requestId);
      if (prev && p.redirectResponse) {        // predošlý skok presmerovania skončil: jeho hlavičky prišli
        const n = nonnegative(p.redirectResponse.encodedDataLength);
        add(prev.key, 'rx', n);
        if (prev.page) add(prev.key, 'page_rx', n);
        pending.delete(p.requestId);
      }
      const host = hostOf(r.url);
      if (!host) return;
      const page = !API_TYPES.has(p.type);
      const key = (page ? 'page ' : 'api ') + host;
      if (pending.size >= MAX_PENDING) pending.delete(pending.keys().next().value);
      const txh = headerBytes(r.headers);
      pending.set(p.requestId, {key, page, hdr: 0, enc: 0, dec: 0, status: 0, cached: false, txh, t: now(),
        http: /^https?:/i.test(r.url)});
      add(key, 'requests', 1);
      if (page) add(key, 'page_requests', 1);
      add(key, 'tx', requestBytes(r));
    });
    onPage('Network.requestWillBeSentExtraInfo', p => {      // skutočné hlavičky vrátane cookies (len spresnenie odhadu)
      const e = pending.get(p.requestId);
      if (!e) return;
      const full = headerBytes(p.headers);
      if (full > e.txh) { add(e.key, 'tx', full - e.txh); e.txh = full; }
    });
    onPage('Network.requestServedFromCache', p => { const e = pending.get(p.requestId); if (e) e.cached = true; });
    onPage('Network.responseReceived', p => {
      const e = pending.get(p.requestId), r = p.response || {};
      if (!e) return;
      e.status = r.status || 0;
      e.hdr = nonnegative(r.encodedDataLength);
      e.identity = !Object.entries(r.headers || {}).some(([k, v]) =>
        k.toLowerCase() === 'content-encoding' && String(v).trim().toLowerCase() !== 'identity');
      if (r.fromDiskCache || r.fromServiceWorker || r.fromPrefetchCache || r.fromEarlyHints) e.cached = true;
      if (e.http && !e.cached && Number.isInteger(r.status) && r.status >= 200 && r.status <= 599) {
        e.http = false;
        observe(r.status);
      }
    });
    onPage('Network.dataReceived', p => {
      const e = pending.get(p.requestId);
      if (e) { e.dec += nonnegative(p.dataLength); e.enc += nonnegative(p.encodedDataLength); }
    });
    function finish(p, aborted) {
      const e = pending.get(p.requestId);
      if (!e) return;
      pending.delete(p.requestId);    // rozhoduje prvá koncová udalosť
      // Pri prerušení môže CDP oznámiť dáta skôr než ich sieťovú dĺžku. Dĺžky sa dorovnávajú
      // za celú odpoveď (nie po kusoch); pri kompresii je známa iba dolná hranica zo siete.
      const partial = e.identity && !e.cached ? Math.max(e.enc, e.dec) : e.enc;
      const n = aborted ? e.hdr + partial : nonnegative(p.encodedDataLength);
      if (e.cached) add(e.key, 'cached', 1);
      add(e.key, 'rx', n);
      if (e.page) add(e.key, 'page_rx', n);
      if (n > e.hdr) add(e.key, 'body_wire', n - e.hdr);
      if (n > e.hdr || (aborted && !e.cached)) add(e.key, 'body', e.dec);
      if (aborted || e.status >= 400) { add(e.key, 'failed', 1); add(e.key, 'failed_rx', n); }
    }
    onPage('Network.loadingFinished', p => finish(p, false));
    onPage('Network.loadingFailed', p => finish(p, true));
    onPage('Network.webSocketCreated', p => { const h = hostOf(p.url); if (h) sockets.set(p.requestId, 'ws ' + h); });
    onPage('Network.webSocketFrameReceived', p => {
      const key = sockets.get(p.requestId);
      if (key) { add(key, 'ws_rx', frameBytes(p.response, false)); add(key, 'ws_frames', 1); }
    });
    onPage('Network.webSocketFrameSent', p => {
      const key = sockets.get(p.requestId);
      if (key) { add(key, 'ws_tx', frameBytes(p.response, true)); add(key, 'ws_frames', 1); }
    });
    onPage('Network.webSocketClosed', p => { sockets.delete(p.requestId); });
    // Udalosti bez konca (zatvorená karta, stratená udalosť) sa po 5 min zahodia – pamäť je ohraničená.
    sessions.add({s, pending});
  }
  const sessions = new Set();

  // Interný prenos automat -> brána (gzip POST /api/ingest): položky, ich JSON a podiel skomprimovaného tela.
  function internal(items, json, wire) {
    add(null, 'internal_items', items);
    add(null, 'internal_bytes', json);
    add(null, 'internal_wire', wire);
  }

  function snapshot() {
    const old = now() - PENDING_SEC;
    for (const x of sessions) {
      for (const [id, e] of x.pending) if (e.t < old) x.pending.delete(id);
      if (x.s.closed && !x.pending.size) sessions.delete(x);
    }
    return {schema: SCHEMA, method: METHOD, site, epoch, since, at: now(), c: {...c},
      endpoints: Object.fromEntries([...eps].map(([k, v]) => [k, {...v}]))};
  }
  return {attach, internal, snapshot, httpWindow};
}
