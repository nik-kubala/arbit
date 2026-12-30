import { h } from './core.js';

let closeCurrent;
const seq = q => Number.isSafeInteger(q) && q >= 0;
export const RESTART_GAP = 'Po reštarte môžu v histórii chýbať zmeny.';

// Only the trusted /operator host mounts this module. The read-only proxy does not import it.
export function mountOperatorStream(root, { bookmaker, inspectorOrigin, redesignOperator = false } = {}) {
  closeCurrent?.();
  const status = h('p', { role: 'status' }, 'Pripájanie…');
  const note = h('p', { role: 'note' });
  const list = h('ol');
  const panel = h('section', { 'aria-label': 'Živý kanál zmien' }, status, note, list);
  root.replaceChildren(panel);
  const abort = new AbortController();
  let es;
  function unmount() {
    abort.abort();
    es?.close();
    es = null;
    window.removeEventListener('pagehide', unmount);
    panel.remove();
    if (closeCurrent === unmount) closeCurrent = null;
  }
  closeCurrent = unmount;
  window.addEventListener('pagehide', unmount);
  const authorized = location.pathname === '/operator' && inspectorOrigin === document.body.dataset.operatorOrigin
    || redesignOperator && ['/operator/redesign/', '/operator/legacy/'].includes(location.pathname) &&
       document.querySelector('meta[name="surebet-operator"]')?.content === "enabled";
  if (!authorized || !['https:', 'http:'].includes(location.protocol) ||
      inspectorOrigin !== location.origin ||
      typeof bookmaker !== 'string' || !bookmaker.trim()) {
    status.textContent = 'Kanál je dostupný iba v operátorskom rozhraní pre vybranú stávkovku.';
    return unmount;
  }

  const key = `inspector.stream.${bookmaker}`;
  let epoch = null, after = 0;
  function save() {
    try { sessionStorage.setItem(key, JSON.stringify({ epoch, after })); } catch { /* resume in memory */ }
  }
  function open() {
    es?.close();
    const query = new URLSearchParams({ bk: bookmaker, epoch: epoch ?? '', after: String(after) });
    const stream = es = new EventSource(`${inspectorOrigin}/api/stream?${query}`);
    function listen(type, handle) {
      stream.addEventListener(type, event => {
        if (es !== stream) return;
        try { handle(JSON.parse(event.data), event); } catch {
          stream.close(); es = null;
          status.textContent = 'Kanál zastavený: neplatné údaje Inspectora.';
        }
      });
    }
    listen('hello', d => {
      if (typeof d.epoch !== 'string' || !d.epoch || !seq(d.after) || !seq(d.seq) || d.after > d.seq) throw Error();
      if (epoch !== d.epoch || after > d.seq) {
        if (epoch !== null) note.textContent = epoch !== d.epoch ? 'Nová epocha histórie. Staré poradové čísla neplatia.' : 'Medzera: uložený kurzor je za koncom histórie.';
        list.replaceChildren(); epoch = d.epoch; after = d.after; save();
        open(); // The native reconnect URL must carry the new epoch, never the old Last-Event-ID.
        return;
      }
      status.textContent = `Živý kanál: ${bookmaker}`;
    });
    listen('gap', d => {
      if (!seq(d.after) || !seq(d.oldest) || d.oldest <= d.after) throw Error();
      const range = d.oldest > d.after + 1 ? `Medzera v histórii: #${d.after + 1} – #${d.oldest - 1}.` : '';
      note.textContent = d.reason === 'unclean_restart' ? `${range} ${RESTART_GAP}`.trim() : range;
      after = Math.max(after, d.oldest - 1); save();
    });
    listen('entries', (rows, event) => {
      if (!Array.isArray(rows) || !rows.length || !rows.every(r => seq(r.q)) || String(rows.at(-1).q) !== event.lastEventId) throw Error();
      for (const r of rows) {
        if (r.q <= after) continue;
        if (r.q > after + 1) note.textContent = `Medzera v histórii: #${after + 1} – #${r.q - 1}.`;
        list.prepend(h('li', null, `#${r.q} · ${r.k}`, r.e ? ` · ${r.e}` : '', r.x ? ` · ${r.x}` : ''));
        if (list.childElementCount > 100) list.lastElementChild.remove();
        after = r.q;
      }
      save();
    });
    stream.onerror = () => {
      if (es === stream) status.textContent = stream.readyState === EventSource.CLOSED ? 'Kanál odpojený.' : 'Obnovuje sa spojenie…';
    };
  }
  async function start() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(key));
      if (typeof saved?.epoch === 'string' && saved.epoch && seq(saved.after)) {
        epoch = saved.epoch; after = saved.after;
      }
    } catch { /* missing/invalid storage: bootstrap from Inspector */ }
    if (epoch === null) {
      const query = new URLSearchParams({ bk: bookmaker, limit: '1' });
      const res = await fetch(`${inspectorOrigin}/api/feed?${query}`, { mode: 'same-origin', redirect: 'error', cache: 'no-store', signal: abort.signal });
      if (!res.ok) throw Error();
      const d = await res.json();
      if (!(d.epoch === null || typeof d.epoch === 'string' && d.epoch) || !seq(d.seq)) throw Error();
      epoch = d.epoch; after = d.seq;
      if (abort.signal.aborted) return;
      save();
    }
    open();
  }
  start().catch(() => { if (!abort.signal.aborted) status.textContent = 'Kanál Inspectora sa nepodarilo otvoriť.'; });
  return unmount;
}
