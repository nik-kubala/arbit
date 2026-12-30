// Regresia: riadok konca epizódy v „Nedávnych epizódach" musí zobraziť dôvod, nie [object HTMLSpanElement].
// Spustenie: node --test surebet/inspector/redesign/static/archive_episode_end.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mountArchive } from './archive.js';

// Minimálny DOM (rovnaký štýl ako analytics.test.mjs) — stačí na skutočný mount archívu.
const iface = (tag, svg) => `${svg ? 'SVG' : 'HTML'}${tag[0].toUpperCase()}${tag.slice(1)}Element`;

class Element {
  constructor(tag, name) {
    this.tag = tag;
    this.children = [];
    this.attrs = {};
    this.on = {};
    this.dataset = {};
    this._classes = new Set();
    this.style = { setProperty() {} };
    Object.defineProperty(this, Symbol.toStringTag, { value: name });
  }
  get firstChild() { return this.children[0]; }
  get childNodes() { return this.children; }
  append(...kids) {
    kids.flat(Infinity).forEach((k) => { if (k != null && k !== false) this.children.push(k); });
  }
  appendChild(kid) { this.append(kid); return kid; }
  removeChild(kid) { this.children.splice(this.children.indexOf(kid), 1); return kid; }
  addEventListener(type, fn) { (this.on[type] ||= []).push(fn); }
  click() { (this.on.click || []).forEach((fn) => fn({ target: this })); }
  focus() {}
  get className() { return [...this._classes].join(' '); }
  set className(v) { this._classes = new Set(String(v).split(/\s+/).filter(Boolean)); }
  get classList() {
    const cs = this._classes;
    return {
      add: (...names) => names.forEach((n) => cs.add(n)),
      remove: (...names) => names.forEach((n) => cs.delete(n)),
      contains: (n) => cs.has(n),
      toggle: (n, force) => {
        const on = force === undefined ? !cs.has(n) : !!force;
        if (on) cs.add(n); else cs.delete(n);
        return on;
      },
    };
  }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return key in this.attrs ? this.attrs[key] : null; }
  get textContent() { return this.children.map((k) => k.textContent ?? String(k)).join(''); }
  set textContent(v) { this.children = v === '' ? [] : [String(v)]; }
}

globalThis.Node = Element;
globalThis.document = {
  createElement: (tag) => new Element(String(tag).toLowerCase(), iface(String(tag).toLowerCase(), false)),
  createElementNS: (_ns, tag) => new Element(String(tag), iface(String(tag), true)),
  createTextNode: (text) => String(text),
};

const settle = async () => {
  for (let i = 0; i < 4; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
};
const descendants = (el, out = []) => {
  for (const kid of el.children) {
    if (typeof kid !== 'string') { out.push(kid); descendants(kid, out); }
  }
  return out;
};

// Reálny mount archívu → prepnutie na „Nedávne epizódy" → skutočný render kariet epizód.
async function renderRecent(rows) {
  globalThis.fetch = async (path) => ({
    ok: true, status: 200,
    json: async () => (String(path).includes('/history/recent')
      ? { enabled: true, rows, total: rows.length, next_cursor: null, as_of: 1700000600 }
      : { enabled: true, rows: [], total: 0, next_cursor: null, as_of: 1700000600, sports: {} }),
  });
  const root = document.createElement('div');
  const unmount = mountArchive(root);
  await settle();
  const tab = descendants(root).find((el) => el.tag === 'button' && el.textContent.trim() === 'Nedávne epizódy');
  assert.ok(tab, 'prepínač „Nedávne epizódy" sa nenašiel');
  tab.click();
  await settle();
  return { ends: descendants(root).filter((el) => el.classList.contains('ax-ep-end')), unmount };
}

const terminal = {
  id: 41, state: 'ended', sport: 'tennis', profit: 3.25, best_profit: 3.25,
  since: 1700000000, last_seen: 1700000300, ended_at: 1700000600, transitions_count: 4,
  identity_verified: true, publication_verified: true,
  end_kind: 'expired', end_cause: 'revalidation_stale', reason: 'Revalidácia zisku je zastaraná',
  event: { home: 'Žilina', away: 'Trnava' },
};
const interrupted = {
  id: 43, state: 'interrupted', sport: 'football', profit: null,
  since: 1700000000, last_seen: 1700000200, ended_at: 1700000300, transitions_count: 2,
  identity_verified: null, publication_verified: null,
  end_kind: 'interrupted', end_cause: null, reason: 'Scanner sa reštartoval počas aktívneho výskytu',
  event: { home: 'Sparta', away: 'Slavia' },
};

test('koniec epizódy zobrazí dôvod epizódy, nie [object HTMLSpanElement]', async () => {
  const markup = '<img src=x onerror=alert(1)>';
  const second = { ...terminal, id: 42, end_kind: 'ended', end_cause: markup, reason: 'Natívny kurz už nie je dostupný' };
  const { ends, unmount } = await renderRecent([terminal, second]);
  try {
    assert.equal(ends.length, 2);
    assert.equal(ends[0].textContent, 'Expirácia kurzov · revalidation_stale · Revalidácia zisku je zastaraná');
    assert.equal(ends[1].textContent, `Ukončená · ${markup} · Natívny kurz už nie je dostupný`);
    // Iba text: dôvod ani značky sa nesmú parsovať do elementov riadku.
    assert.ok(ends.every((el) => el.children.length === 1 && typeof el.children[0] === 'string'));
  } finally { unmount(); }
});

test('prerušená epizóda bez dôvodu konca: dôvod a oddeľovače zostanú', async () => {
  const { ends, unmount } = await renderRecent([interrupted]);
  try {
    assert.equal(ends.length, 1);
    assert.equal(ends[0].textContent, 'Prerušená · Scanner sa reštartoval počas aktívneho výskytu');
  } finally { unmount(); }
});

test('dôvod s HTML znakmi zostane textom riadku', async () => {
  const reason = '<b>kurz</b> & "úvodzovky"';
  const { ends, unmount } = await renderRecent([{ ...interrupted, reason }]);
  try {
    assert.equal(ends.length, 1);
    assert.equal(ends[0].textContent, `Prerušená · ${reason}`);
    assert.deepEqual(ends[0].children, [`Prerušená · ${reason}`]);
  } finally { unmount(); }
});
