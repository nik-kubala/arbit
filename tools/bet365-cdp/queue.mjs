// Fronta odosielania na server – oddelená od main.mjs, aby sa dala testovať bez Chrome a bez siete.
// Pravidlá: 413 = dávka je pre server príliš veľká -> rozdeliť na polovice a skúsiť znova; zahodí sa len tá
// jedna položka, ktorá je príliš veľká aj sama (inak by jedna obria snímka ticho zmazala aj prijateľné položky).
// Tá istá odmietnutá dávka sa nikdy neposiela znova (polovice sú vždy menšie, delenie sa teda zastaví).
// Ostatné chyby servera sa skúšajú znova (najviac `keep` položiek v rade).
import zlib from 'node:zlib';

export function createQueue({api, now, say = () => {}, keep = 300, size = 30}) {
  const up = {queue: [], busy: false, last: 0, errors: 0, error: ''};
  const gzip = items => zlib.gzipSync(JSON.stringify({items}));
  // `dropped` = položky odmietnuté samy o sebe (413), `unsent` = položky, ktoré treba vrátiť do fronty (výpadok).
  async function deliver(items, dropped, unsent) {
    let r;
    try { r = await api('/api/ingest', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Gzip': '1'}, body: gzip(items)}); }
    catch (e) { unsent.push(...items); throw e; }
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
    try {
      await deliver(items, dropped, unsent);
      if (dropped.length) { up.errors++; up.error = 'HTTP 413'; say('Server odmietol príliš veľkú položku (HTTP 413) – ' + dropped.length + ' položiek zahodených.'); }
      else { up.last = now(); up.error = ''; }
    } catch (e) {
      up.errors++; up.error = /^HTTP [1-5]\d\d$/.test(e.message) ? e.message : 'network';
    } finally {
      if (unsent.length) up.queue = unsent.concat(up.queue).slice(-keep);       // výpadok servera (napr. aktualizácia) – skúsiť znova
      up.busy = false;
    }
  }
  return {up, flush};
}
