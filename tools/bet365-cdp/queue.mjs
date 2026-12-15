// Fronta odosielania na server – oddelená od main.mjs, aby sa dala testovať bez Chrome a bez siete.
// Pravidlá: 413 = dávka je pre server príliš veľká -> rozdeliť na polovice a skúsiť znova; zahodí sa len tá
// jedna položka, ktorá je príliš veľká aj sama (inak by jedna obria snímka ticho zmazala aj prijateľné položky).
// Tá istá odmietnutá dávka sa nikdy neposiela znova (polovice sú vždy menšie, delenie sa teda zastaví).
// Ostatné chyby servera sa skúšajú znova (najviac `keep` položiek v rade).
// Fronta má strop `keep` položiek a `bytes` bajtov aj pri pomalom úspešnom POSTe; prebytok sa zahodí
// od najstarších a počíta sa v `up.dropped`.
import zlib from 'node:zlib';

// `sent(items, sizeOf, wire, ok)`: po každom POSTe (aj neúspešnom) – meranie interného prenosu (traffic.mjs).
export function createQueue({api, now, say = () => {}, keep = 300, size = 30, bytes = 64 * 1024 * 1024, sent = () => {}, isStopped = () => false}) {
  const maxKeep = Number.isFinite(Number(keep)) && Number(keep) >= 0 ? Math.floor(Number(keep)) : 300;
  const batchSize = Number.isFinite(Number(size)) && Number(size) >= 1 ? Math.floor(Number(size)) : 30;
  const maxBytes = Number.isFinite(Number(bytes)) && Number(bytes) >= 1 ? Math.floor(Number(bytes)) : 64 * 1024 * 1024;
  const up = {queue: null, busy: false, last: 0, errors: 0, error: '', dropped: 0, bytes: 0};
  const sizes = new WeakMap();
  const receipts = new WeakMap();
  const isObj = v => v !== null && typeof v === 'object';
  let chainTimer = null;
  function receipt(item) {
    if (!isObj(item)) return Promise.resolve(false);
    return new Promise(resolve => {
      const timer = setTimeout(() => receipts.get(item)?.(false), 15000);
      receipts.set(item, ok => {
        clearTimeout(timer);
        receipts.delete(item);
        resolve(ok);
      });
      up.queue.push(item);
      void flush();
    });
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
  // Fronta je ohraničená pri každom `push`, teda aj počas pomalého (ale úspešného) POSTu: inak pamäť rastie
  // rýchlejšie, než flusher stíha. Prebytok sa zahodí od najstarších (rovnaké pravidlo ako pri výpadku) a počet
  // zahoďov je v `up.dropped` + v logu. `bytes` je strop na telá čakajúcich položiek.
  class Queue extends Array {
    static get [Symbol.species]() { return Array; }    // map/slice/splice vracajú obyčajný Array

    push(...items) {
      let dropped = 0;
      for (const item of items) {
        const b = sizeOf(item);
        if (b < 0 || b > maxBytes) { if (isObj(item)) receipts.get(item)?.(false); dropped++; continue; }
        up.bytes += b;
        super.push(item);
      }
      while (this.length && (this.length > maxKeep || up.bytes > maxBytes)) {
        const item = this.shift();
        up.bytes = Math.max(0, up.bytes - Math.max(0, sizeOf(item)));
        if (isObj(item)) receipts.get(item)?.(false);
        dropped++;
      }
      if (dropped) {
        up.dropped += dropped;
        say('Fronta odosielania prekročila strop (' + this.length + ' položiek, '
          + Math.round(up.bytes / 1048576) + ' MiB) – zahodených ' + dropped + ' položiek.');
      }
      return this.length;
    }
  }
  up.queue = new Queue();
  const gzip = items => zlib.gzipSync(JSON.stringify({items}));
  // `dropped` = položky odmietnuté samy o sebe (413), `unsent` = položky, ktoré treba vrátiť do fronty (výpadok).
  async function deliver(items, dropped, unsent) {
    if (!items.length) return;
    let r;
    const body = gzip(items);
    try { r = await api('/api/ingest', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Gzip': '1'}, body}); }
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
    if (chainTimer) { clearImmediate(chainTimer); chainTimer = null; }
    up.busy = true;
    let failed = false;
    const items = up.queue.splice(0, batchSize), dropped = [], unsent = [];
    for (const item of items) up.bytes = Math.max(0, up.bytes - Math.max(0, sizeOf(item)));      // odosielané položky už v strope fronty nie sú
    try {
      await deliver(items, dropped, unsent);
      if (dropped.length) { up.errors++; up.error = 'HTTP 413'; say('Server odmietol príliš veľkú položku (HTTP 413) – ' + dropped.length + ' položiek zahodených.'); }
      else { up.last = now(); up.error = ''; }
    } catch (e) {
      failed = true;
      up.errors++; up.error = /^HTTP [1-5]\d\d$/.test(e.message) ? e.message : 'network';
    } finally {
      for (const item of items) receipts.get(item)?.(false);
      up.dropped += dropped.length;
      if (unsent.length) {      // výpadok servera (napr. aktualizácia) – skúsiť znova, najnovšie ostávajú
        const rest = unsent.concat(up.queue);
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
  return {up, flush, receipt};
}
