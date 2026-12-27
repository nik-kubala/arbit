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
const data = JSON.parse(readFileSync(0, 'utf8'));
const root = new Element('main');
root.clientWidth = 1000;
const stop = mountResources(root, { load: async () => data });
try {
  await new Promise(resolve => setImmediate(resolve));
  const rows = root.find('tbody').children.map(row => row.children.map(cell => cell.text));
  process.stdout.write(JSON.stringify({ rows, text: root.text, dom: root }));
} finally {
  stop();
}
