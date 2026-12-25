import { test } from 'node:test';
import assert from 'node:assert/strict';
import { automationStrip, mountAnalytics } from './analytics.js';

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.style = {}; this.attrs = {}; this.on = {}; }
  append(...kids) { this.children.push(...kids); }
  appendChild(kid) { this.append(kid); }
  replaceChildren(...kids) { this.children = kids; }
  removeChild(kid) { this.children.splice(this.children.indexOf(kid), 1); }
  get firstChild() { return this.children[0]; }
  setAttribute(key, value) { this.attrs[key] = value; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(key, callback) { this.on[key] = callback; }
  get text() { return this.children.map(k => k.text ?? k).join(''); }
  all(tag) { return [this, ...this.children.flatMap(k => k.all?.(tag) || [])].filter(k => k.tag === tag); }
}
globalThis.Node = Element;
globalThis.document = {
  createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag), createTextNode: s => s,
};
const settle = () => new Promise(resolve => setTimeout(resolve));
const overview = count => ({ opportunities: { count, roi: 2, best_roi: 3, pairs: [] }, collectors: [] });

test('loading differs from an unavailable summary', () => {
  assert.match(automationStrip().text, /Načítavam/);
  assert.match(automationStrip(null).text, /nie je dostupný/);
});

test('only the newest window paints and its buttons keep focus', async () => {
  const pending = {};
  globalThis.fetch = url => new Promise(resolve => {
    pending[url.split('=')[1]] = data => resolve({ ok: true, status: 200, json: async () => data, text: async () => JSON.stringify(data) });
  });
  const root = new Element('root');
  const view = mountAnalytics(root, null, false);
  const before = root.all('button').slice(0, 3);
  before[1].on.click();
  assert.deepEqual(root.all('button').slice(0, 3), before);
  assert.deepEqual(before.map(b => b.attrs['aria-current']), [undefined, 'true', undefined]);
  pending['7d'](overview(77));
  await settle();
  pending['24h'](overview(11));
  await settle();
  assert.match(root.text, /Arbitráže77/);
  view.lock();
  assert.match(root.text, /Automatizácia nie je dostupná/);
  view.unmount();
  assert.equal(root.text, '');
});

test('locking replaces private totals, also when their reply arrives late', async () => {
  globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => overview(1), text: async () => JSON.stringify(overview(1)) });
  let unlocked = true, reply;
  const root = new Element('root');
  const view = mountAnalytics(root, { isUnlocked: () => unlocked, automation: () => new Promise(r => { reply = r; }) }, true);
  unlocked = false;
  view.lock();
  reply({ available: true, window: '24h', completed: 98765, skipped: 0, ended_before_submit: 0, reasons: [] });
  await settle();
  assert.doesNotMatch(root.text, /98.?765/);
  assert.equal(root.all('a')[0].attrs.href, 'static/preview.html#tracker');
});

test('unlock link stays on the current page pathname', async () => {
  const prev = globalThis.location;
  globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => overview(1), text: async () => JSON.stringify(overview(1)) });
  try {
    for (const pathname of ['/', '/operator/redesign/']) {
      globalThis.location = { pathname };
      const root = new Element('root');
      const view = mountAnalytics(root, { isUnlocked: () => false }, true);
      await settle();
      assert.equal(root.all('a')[0].attrs.href, pathname + '#tracker');
      view.unmount();
    }
  } finally {
    globalThis.location = prev;
  }
});
