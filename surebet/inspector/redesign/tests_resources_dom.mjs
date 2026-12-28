// Render the Python test's cached snapshot without a server or browser.
import { readFileSync } from 'node:fs';
import { mountResources } from './static/resources.js';

class Element extends EventTarget {
  constructor(tag) {
    super();
    Object.assign(this, { tag, children: [], attrs: {}, dataset: {}, style: {} });
  }
  append(...kids) { this.children.push(...kids); }
  appendChild(kid) { this.append(kid); }
  replaceChildren(...kids) { this.children = kids; }
  setAttribute(key, value) { this.attrs[key] = value; }
  get text() { return this.children.map(k => k.text ?? k).join(' '); }
  find(tag) { return this.tag === tag ? this : this.children.map(k => k.find?.(tag)).find(Boolean); }
}
globalThis.Node = Element;
globalThis.document = Object.assign(new EventTarget(), {
  createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag), createTextNode: s => s,
});
const input = JSON.parse(readFileSync(0, 'utf8'));
const responses = Array.isArray(input) ? input : [input.view ?? input];
const elapsed = Number(process.argv[2] || 0);
const timers = new Map();
let ms = 0;
Date.now = () => 1800000000000 + ms;
globalThis.setTimeout = (fn, delay) => { timers.set(fn, ms + delay); return fn; };
globalThis.clearTimeout = fn => timers.delete(fn);
const root = new Element('main');
root.clientWidth = 1000;
const stop = mountResources(root, { load: async () => {
  ms += (input.delay || 0) * 1000;
  return responses.shift() ?? new Promise(() => {});
} });
let result;
try {
  await new Promise(resolve => setImmediate(resolve));
  while (timers.size) {
    const [fn, at] = [...timers].sort((a, b) => a[1] - b[1])[0];
    if (at > elapsed * 1000) break;
    ms = at;
    timers.delete(fn);
    fn();
    await new Promise(resolve => setImmediate(resolve));
  }
  const rows = (root.find('tbody')?.children || []).map(row => row.children.map(cell => cell.text));
  result = { rows, text: root.text, dom: { ...root } };
} finally {
  stop();
}
process.stdout.write(JSON.stringify({ ...result, pendingTimers: timers.size }));
