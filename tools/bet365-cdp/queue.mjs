// Fronta odosielania na server – oddelená od main.mjs, aby sa dala testovať bez Chrome a bez siete.
// Pravidlá: 413 = dávka je pre server príliš veľká -> rozdeliť na polovice a skúsiť znova; zahodí sa len tá
// jedna položka, ktorá je príliš veľká aj sama (inak by jedna obria snímka ticho zmazala aj prijateľné položky).
// Tá istá odmietnutá dávka sa nikdy neposiela znova (polovice sú vždy menšie, delenie sa teda zastaví).
// Ostatné chyby servera sa skúšajú znova (najviac `keep` položiek v rade).
// Fronta má strop `keep` položiek a `bytes` bajtov aj pri pomalom úspešnom POSTe; prebytok sa zahodí
// od najstarších a počíta sa v `up.dropped`.
import zlib from 'node:zlib';
import {markerSite} from './plan.mjs';
import {DEFAULT_SITE_QUEUE_BUDGET, siteQueueBudget} from './browser-budget.mjs';

const SITE_HEADER_RE = /^[A-Za-z0-9_.-]{1,32}$/;

function gzipAsync(payload) {
  return new Promise((resolve, reject) => {
    zlib.gzip(payload, (err, buf) => (err ? reject(err) : resolve(buf)));
  });
}

// `sent(items, sizeOf, wire, ok)`: po každom POSTe (aj neúspešnom) – meranie interného prenosu (traffic.mjs).
export function createQueue({
  api,
  now,
  say = () => {},
  keep = 300,
  size = 30,
  bytes = 64 * 1024 * 1024,
  batchMaxBytes = Infinity,
  asyncGzip = false,
  site = null,
  sent = () => {},
  isStopped = () => false,
  onChange = null,
  clockMs = () => Date.now(),
}) {
  const maxKeep = Number.isFinite(Number(keep)) && Number(keep) >= 0 ? Math.floor(Number(keep)) : 300;
  const batchSize = Number.isFinite(Number(size)) && Number(size) >= 1 ? Math.floor(Number(size)) : 30;
  const maxBytes = Number.isFinite(Number(bytes)) && Number(bytes) >= 1 ? Math.floor(Number(bytes)) : 64 * 1024 * 1024;
  const maxBatchBytes = Number.isFinite(Number(batchMaxBytes)) && Number(batchMaxBytes) >= 1 ? Math.floor(Number(batchMaxBytes)) : Infinity;
  const siteHeader = typeof site === 'string' && SITE_HEADER_RE.test(site) ? site : null;
  const up = {queue: null, busy: false, last: 0, errors: 0, error: '', errorsByCode: {}, dropped: 0, bytes: 0};
  const sizes = new WeakMap();
  const receipts = new WeakMap();
  const isObj = v => v !== null && typeof v === 'object';
  let chainTimer = null;
  let consecutive503 = 0;
  let backoffUntilMs = 0;

  function recordErrorCode(code) {
    if (Object.prototype.hasOwnProperty.call(up.errorsByCode, code)) {
      up.errorsByCode[code]++;
    } else if (Object.keys(up.errorsByCode).length < 16) {
      up.errorsByCode[code] = 1;
    } else {
      up.errorsByCode.other = (up.errorsByCode.other || 0) + 1;
    }
  }

  const sizeOf = item => {
    if (!isObj(item)) return -1;
    let b = sizes.get(item);
    if (b === undefined) {
      try {
        const s = JSON.stringify(item);
        if (typeof s !== 'string') return -1;
        b = Buffer.byteLength(s);
        sizes.set(item, b);
      } catch (_) { return -1; }
    }
    return b;
  };

  function dropOldest(arr) {
    // Bežné položky sa zahadzujú skôr než čakajúce C4 receipt potvrdenia; ak sú vo fronte len receipt položky, ide najstaršia.
    let idx = 0;
    for (let i = 0; i < arr.length; i++) {
      if (!receipts.has(arr[i])) { idx = i; break; }
    }
    const [item] = arr.splice(idx, 1);
    up.bytes = Math.max(0, up.bytes - Math.max(0, sizeOf(item)));
    if (isObj(item)) receipts.get(item)?.(false);
    return item;
  }

  // Fronta je ohraničená pri každom `push`, teda aj počas pomalého (ale úspešného) POSTu: inak pamäť rastie
  // rýchlejšie, než flusher stíha. Prebytok sa zahodí od najstarších (rovnaké pravidlo ako pri výpadku) a počet
  // zahoďov je v `up.dropped` + v logu. `bytes` je strop na telá čakajúcich položiek.
  class Queue extends Array {
    static get [Symbol.species]() { return Array; }    // map/slice/splice vracajú obyčajný Array

    _trimOwn() {
      let dropped = 0;
      while (this.length && (this.length > maxKeep || up.bytes > maxBytes)) {
        dropOldest(this);
        dropped++;
      }
      return dropped;
    }

    _reportDropped(dropped) {
      if (!dropped) return;
      up.dropped += dropped;
      say('Fronta odosielania prekročila strop (' + this.length + ' položiek, '
        + Math.round(up.bytes / 1048576) + ' MiB) – zahodených ' + dropped + ' položiek.');
    }

    push(...items) {
      let dropped = 0;
      for (const item of items) {
        const b = sizeOf(item);
        if (b < 0 || b > maxBytes) { if (isObj(item)) receipts.get(item)?.(false); dropped++; continue; }
        up.bytes += b;
        super.push(item);
      }
      dropped += this._trimOwn();
      this._reportDropped(dropped);
      if (onChange && items.length) onChange();
      return this.length;
    }

    // Prioritné zaradenie (C4 revalidácia `waitForReceipt`): predbehne bežné dávky v rámci tej istej stávkovky,
    // pričom medzi prioritnými položkami zachováva presné FIFO poradie.
    pushPriority(item) {
      const b = sizeOf(item);
      if (b < 0 || b > maxBytes) {
        if (isObj(item)) receipts.get(item)?.(false);
        this._reportDropped(1);
        return this.length;
      }
      let pos = 0;
      while (pos < this.length && receipts.has(this[pos])) pos++;
      up.bytes += b;
      this.splice(pos, 0, item);
      const dropped = this._trimOwn();
      this._reportDropped(dropped);
      if (onChange) onChange();
      return this.length;
    }
  }
  up.queue = new Queue();

  function receipt(item) {
    if (!isObj(item)) return Promise.resolve(false);
    return new Promise(resolve => {
      const timer = setTimeout(() => receipts.get(item)?.(false), 15000);
      receipts.set(item, ok => {
        clearTimeout(timer);
        receipts.delete(item);
        resolve(ok);
      });
      up.queue.pushPriority(item);
      void flush();
    });
  }

  function purge(predicate) {
    if (typeof predicate !== 'function') return 0;
    let removed = 0;
    for (let i = up.queue.length - 1; i >= 0; i--) {
      const item = up.queue[i];
      if (!predicate(item)) continue;
      up.bytes = Math.max(0, up.bytes - Math.max(0, sizeOf(item)));
      up.queue.splice(i, 1);
      if (isObj(item)) receipts.get(item)?.(false);
      removed++;
    }
    return removed;
  }

  function trimToBytes(targetBytes) {
    const cap = Math.max(0, Number.isFinite(Number(targetBytes)) ? Number(targetBytes) : 0);
    let dropped = 0;
    while (up.queue.length && up.bytes > cap) {
      dropOldest(up.queue);
      dropped++;
    }
    if (dropped) {
      up.dropped += dropped;
      say('Globálny strop fronty odosielania (' + up.queue.length + ' položiek, '
        + Math.round(up.bytes / 1048576) + ' MiB) – zahodených ' + dropped + ' položiek.');
    }
    return dropped;
  }

  function takeBatch() {
    if (!up.queue.length) return [];
    let count = 0;
    let takenBytes = 0;
    const limit = Math.min(batchSize, up.queue.length);
    // Prioritné C4 receipt položky nikdy nevezmú so sebou hromadný bulk backlog (4s C4 deadline);
    // susedné prioritné receipt položky sa stále dávkujú spolu až po limit/batchMaxBytes.
    const priorityBatch = receipts.has(up.queue[0]);
    while (count < limit) {
      if (priorityBatch && !receipts.has(up.queue[count])) break;
      const b = Math.max(0, sizeOf(up.queue[count]));
      if (count > 0 && takenBytes + b > maxBatchBytes) break;
      takenBytes += b;
      count++;
    }
    return up.queue.splice(0, count);
  }

  const gzip = items => zlib.gzipSync(JSON.stringify({items}));
  const postHeaders = siteHeader
    ? {'Content-Type': 'application/json', 'X-Gzip': '1', 'X-Surebet-Site': siteHeader}
    : {'Content-Type': 'application/json', 'X-Gzip': '1'};

  // `dropped` = položky odmietnuté samy o sebe (413), `unsent` = položky, ktoré treba vrátiť do fronty (výpadok).
  async function deliver(items, dropped, unsent) {
    if (!items.length) return;
    let r;
    const body = asyncGzip ? await gzipAsync(JSON.stringify({items})) : gzip(items);
    try { r = await api('/api/ingest', {method: 'POST', headers: postHeaders, body}); }
    catch (e) { sent(items, sizeOf, body.length, false); unsent.push(...items); throw e; }
    if (!r || typeof r !== 'object') { sent(items, sizeOf, body.length, false); unsent.push(...items); throw new Error('invalid_response'); }
    sent(items, sizeOf, body.length, r.ok);
    if (!r.ok && r.status !== 413) { unsent.push(...items); throw new Error('HTTP ' + r.status); }
    if (r.status !== 413) {
      if (items.some(item => receipts.has(item))) {
        let reply;
        try { reply = await r.json(); } catch { /* nečitateľný príjem nie je potvrdenie */ }
        const rejected = reply?.rejected_indices ?? [];
        const valid = reply?.ok === true && Array.isArray(rejected) &&
          rejected.every(i => Number.isInteger(i) && i >= 0 && i < items.length) &&
          reply.accepted === items.length - new Set(rejected).size;
        items.forEach((item, i) => receipts.get(item)?.(valid && !rejected.includes(i)));
      }
      return;
    }
    if (items.length <= 1) { if (items.length) dropped.push(items[0]); return; }      // príliš veľká aj samotná položka
    const half = Math.ceil(items.length / 2);
    try { await deliver(items.slice(0, half), dropped, unsent); }
    catch (e) { unsent.push(...items.slice(half)); throw e; }      // výpadok pri prvej polovici: druhá sa vráti tiež
    await deliver(items.slice(half), dropped, unsent);
  }

  async function flush() {
    if (up.busy || !up.queue.length) return;
    // Priority C4 receipts bypass 503 bulk backoff so revalidation stays responsive.
    const hasPriority = receipts.has(up.queue[0]);
    if (!hasPriority && backoffUntilMs > clockMs()) return;
    if (chainTimer) { clearImmediate(chainTimer); chainTimer = null; }
    up.busy = true;
    let failed = false;
    const prevError = up.error;
    const items = takeBatch(), dropped = [], unsent = [];
    for (const item of items) up.bytes = Math.max(0, up.bytes - Math.max(0, sizeOf(item)));      // odosielané položky už v strope fronty nie sú
    try {
      await deliver(items, dropped, unsent);
      if (dropped.length) {
        up.errors++; up.error = 'HTTP 413'; recordErrorCode('HTTP 413');
        say('Server odmietol príliš veľkú položku (HTTP 413) – ' + dropped.length + ' položiek zahodených.');
      } else {
        consecutive503 = 0; backoffUntilMs = 0;
        up.last = now(); up.error = '';
      }
    } catch (e) {
      failed = true;
      const code = /^HTTP [1-5]\d\d$/.test(e.message)
        ? e.message
        : (e?.name === 'TimeoutError' || e?.name === 'AbortError' ? 'timeout' : 'network');
      up.errors++; up.error = code; recordErrorCode(code);
      if (code === 'HTTP 503') {
        consecutive503++;
        backoffUntilMs = clockMs() + Math.min(4000, 500 * (2 ** Math.min(3, consecutive503 - 1)));
      }
      if (code !== prevError || up.errors === 1 || up.errors % 10 === 0) {
        say('Upload chyba (' + code + ', #' + up.errors + ', fronta ' + (up.queue.length + unsent.length)
          + ' položiek, ' + Math.round(up.bytes / 1048576) + ' MiB).');
      }
    } finally {
      for (const item of items) receipts.get(item)?.(false);
      up.dropped += dropped.length;
      if (unsent.length) {      // výpadok servera (napr. aktualizácia) – skúsiť znova, prioritné receipt ostávajú vpredu
        const prio = [], normal = [];
        for (const it of up.queue) (receipts.has(it) ? prio : normal).push(it);
        const rest = prio.concat(unsent, normal);
        up.queue = new Queue();
        up.bytes = 0;
        up.queue.push(...rest);
      }
      up.busy = false;
      // Po úspešnej dávke hneď zreťaz ďalšiu (bez čakania až 250 ms na setInterval); pri chybe brány
      // nechaj opakovanie na intervale, aby sa neroztočila tesná slučka.
      if (!failed && !unsent.length && up.queue.length && !isStopped() && !chainTimer) {
        chainTimer = setImmediate(() => { chainTimer = null; void flush(); });
      }
    }
  }

  return {up, flush, receipt, purge, trimToBytes};
}

// Izolovaný router front odosielania na úroveň stávkovky (R20 Objective 1):
// každá stávkovka má vlastnú nezávislú frontu, flusher, bajtový/položkový strop a prioritný pruh pre C4 receipt.
// Záplava alebo 413/503/pomalý POST jednej stávkovky nikdy nevyhodí ani nebrzdí inú stávkovku;
// globálny strop RAM (`globalMaxBytes`) orezáva len previnilcov nad ich chránenou spodnou hranicou (`minSiteBytes`).
export function createSiteQueueRouter({
  api,
  now,
  say = () => {},
  sent = () => {},
  isStopped = () => false,
  siteOf = item => markerSite(item && item.url, item && item.via) || 'other',
  budgetFor = site => siteQueueBudget(site),
  globalMaxBytes = DEFAULT_SITE_QUEUE_BUDGET.globalMaxBytes,
  minSiteBytes = DEFAULT_SITE_QUEUE_BUDGET.minSiteBytes,
  asyncGzip = true,
}) {
  const capGlobal = Number.isFinite(Number(globalMaxBytes)) && Number(globalMaxBytes) >= 1
    ? Math.floor(Number(globalMaxBytes))
    : DEFAULT_SITE_QUEUE_BUDGET.globalMaxBytes;
  const floorSite = Number.isFinite(Number(minSiteBytes)) && Number(minSiteBytes) >= 0
    ? Math.floor(Number(minSiteBytes))
    : DEFAULT_SITE_QUEUE_BUDGET.minSiteBytes;
  const queues = new Map();
  let enforcing = false;

  function totalBytes() {
    let total = 0;
    for (const entry of queues.values()) total += entry.up.bytes;
    return total;
  }

  function enforceGlobalCap() {
    if (enforcing) return;
    enforcing = true;
    try {
      let total = totalBytes();
      while (total > capGlobal) {
        let victim = null;
        let bestExcess = 0;
        for (const entry of queues.values()) {
          if (!entry.up.queue.length) continue;
          const floor = Math.min(floorSite, entry.budget.bytes);
          const excess = entry.up.bytes - floor;
          if (excess > bestExcess) {
            bestExcess = excess;
            victim = entry;
          }
        }
        // Záchranná brzda RAM ak súčet podláh (neobvykle veľa zdrojov) presiahne globálny strop: zrež najväčšiu frontu.
        if (!victim) {
          let largest = 0;
          for (const entry of queues.values()) {
            if (entry.up.queue.length && entry.up.bytes > largest) {
              largest = entry.up.bytes;
              victim = entry;
            }
          }
        }
        if (!victim) break;
        const floor = bestExcess > 0 ? Math.min(floorSite, victim.budget.bytes) : 0;
        const need = total - capGlobal;
        const target = Math.max(floor, victim.up.bytes - need);
        const before = victim.up.bytes;
        victim.trimToBytes(target);
        if (victim.up.bytes >= before) break;
        total = totalBytes();
      }
    } finally {
      enforcing = false;
    }
  }

  function keyFor(site) {
    const k = String(site || 'other').trim().toLowerCase();
    return k || 'other';
  }

  function get(site) {
    const key = keyFor(site);
    let entry = queues.get(key);
    if (!entry) {
      const budget = budgetFor(key) || siteQueueBudget(key);
      const q = createQueue({
        api,
        now,
        say: (...args) => say(`[${key}]`, ...args),
        keep: budget.keep,
        size: budget.size,
        bytes: budget.bytes,
        batchMaxBytes: budget.batchMaxBytes,
        asyncGzip,
        site: key,
        sent,
        isStopped,
        onChange: enforceGlobalCap,
      });
      entry = {...q, site: key, budget};
      queues.set(key, entry);
    }
    return entry;
  }

  function siteForItem(item) {
    try { return keyFor(siteOf(item)); } catch (_) { return 'other'; }
  }

  // Bežný upload je neblokujúci (fire-and-forget zaradenie + spustenie nezávislého flushera danej stávkovky),
  // aby pomalý POST brány nikdy nebrzdil worker slučku kolektora.
  function enqueue(item) {
    const entry = get(siteForItem(item));
    entry.up.queue.push(item);
    void entry.flush();
  }

  function receipt(item) {
    const entry = get(siteForItem(item));
    return entry.receipt(item);
  }

  function flush(site = null) {
    if (site != null) {
      const entry = queues.get(keyFor(site));
      return entry ? entry.flush() : Promise.resolve();
    }
    return Promise.all([...queues.values()].map(entry => entry.flush()));
  }

  function purge(site, predicate) {
    const entry = queues.get(keyFor(site));
    return entry ? entry.purge(predicate) : 0;
  }

  function siteSummary(site) {
    const entry = queues.get(keyFor(site));
    if (!entry) {
      return {queue: 0, bytes: 0, dropped: 0, last: 0, last_ok_age: null, errors: 0, error: '', errors_by_code: {}, busy: false};
    }
    const u = entry.up;
    return {
      queue: u.queue.length,
      bytes: u.bytes,
      dropped: u.dropped,
      last: u.last,
      last_ok_age: u.last ? Math.round(now() - u.last) : null,
      errors: u.errors,
      error: u.error,
      errors_by_code: {...u.errorsByCode},
      busy: u.busy,
    };
  }

  function summary() {
    let queue = 0, bytes = 0, dropped = 0, last = 0, errors = 0, busy = false;
    let error = '';
    const errors_by_code = {};
    for (const entry of queues.values()) {
      const u = entry.up;
      queue += u.queue.length;
      bytes += u.bytes;
      dropped += u.dropped;
      if (u.last > last) last = u.last;
      errors += u.errors;
      if (u.error) error = u.error;
      for (const [k, v] of Object.entries(u.errorsByCode || {})) {
        errors_by_code[k] = (errors_by_code[k] || 0) + v;
      }
      if (u.busy) busy = true;
    }
    return {queue, bytes, dropped, last, last_ok_age: last ? Math.round(now() - last) : null, errors, error, errors_by_code, busy};
  }

  return {enqueue, receipt, flush, purge, get, siteSummary, summary, queues};
}
