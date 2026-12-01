// Fronta odosielania na server – oddelená od main.mjs, aby sa dala testovať bez Chrome a bez siete.
// Pravidlá: 413 = dávka je pre server príliš veľká -> rozdeliť na polovice a skúsiť znova; zahodí sa len tá
// jedna položka, ktorá je príliš veľká aj sama (inak by jedna obria snímka ticho zmazala aj prijateľné položky).
// Tá istá odmietnutá dávka sa nikdy neposiela znova (polovice sú vždy menšie, delenie sa teda zastaví).
// Ostatné chyby servera sa skúšajú znova (najviac `keep` položiek v rade).
// Fronta má strop `keep` položiek a `bytes` bajtov aj pri pomalom úspešnom POSTe; prebytok sa zahodí
// od najstarších a počíta sa v `up.dropped`.
import zlib from 'node:zlib';

// `sent(items, sizeOf, wire, ok)`: po každom POSTe (aj neúspešnom) – meranie interného prenosu (traffic.mjs).
export function createQueue({api, now, say = () => {}, keep = 300, size = 30, bytes = 64 * 1024 * 1024, sent = () => {}}) {
  const up = {queue: null, busy: false, last: 0, errors: 0, error: '', dropped: 0, bytes: 0};
  const sizes = new WeakMap();
  const sizeOf = item => {
    let b = sizes.get(item);
    if (b === undefined) { b = Buffer.byteLength(JSON.stringify(item)); sizes.set(item, b); }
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
        if (b > bytes) { dropped++; continue; }
        up.bytes += b;
        super.push(item);
      }
      while (this.length > keep || up.bytes > bytes) {
        up.bytes -= sizeOf(this.shift());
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
    let r;
    const body = gzip(items);
    try { r = await api('/api/ingest', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Gzip': '1'}, body}); }
    catch (e) { sent(items, sizeOf, body.length, false); unsent.push(...items); throw e; }
    sent(items, sizeOf, body.length, r.ok);
    if (!r.ok && r.status !== 413) { unsent.push(...items); throw new Error('HTTP ' + r.status); }
    if (r.status !== 413) return;
    if (items.length === 1) { dropped.push(items[0]); return; }      // príliš veľká aj samotná položka
    const half = Math.ceil(items.length / 2);
    try { await deliver(items.slice(0, half), dropped, unsent); }
    catch (e) { unsent.push(...items.slice(half)); throw e; }      // výpadok pri prvej polovici: druhá sa vráti tiež
    await deliver(items.slice(half), dropped, unsent);
  }
  async function flush() {
    if (up.busy || !up.queue.length) return;
    up.busy = true;
    const items = up.queue.splice(0, size), dropped = [], unsent = [];
    for (const item of items) up.bytes -= sizeOf(item);      // odosielané položky už v strope fronty nie sú
    try {
      await deliver(items, dropped, unsent);
      if (dropped.length) { up.errors++; up.error = 'HTTP 413'; say('Server odmietol príliš veľkú položku (HTTP 413) – ' + dropped.length + ' položiek zahodených.'); }
      else { up.last = now(); up.error = ''; }
    } catch (e) {
      up.errors++; up.error = /^HTTP [1-5]\d\d$/.test(e.message) ? e.message : 'network';
    } finally {
      up.dropped += dropped.length;
      if (unsent.length) {      // výpadok servera (napr. aktualizácia) – skúsiť znova, najnovšie ostávajú
        const rest = unsent.concat(up.queue);
        up.queue = new Queue();
        up.bytes = 0;
        up.queue.push(...rest);
      }
      up.busy = false;
    }
  }
  return {up, flush};
}
