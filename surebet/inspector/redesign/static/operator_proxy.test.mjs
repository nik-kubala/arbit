// Node test čistej payload/logiky operator_proxy (bez DOM/siete). Spustenie:
//   node surebet/inspector/redesign/static/operator_proxy.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import { buildProxyPayload, formatTestResult, mountOperatorProxy, proxyErrorText, proxyRows } from "./operator_proxy.js";

// 1) payload: prázdne heslo sa neposiela (ponechať uložené), clear len po začiarknutí
assert.deepEqual(
  buildProxyPayload(" Fortuna ", { enabled: true, protocol: "socks5h", host: " 127.0.0.1 ", port: "3128", username: "" }),
  { bookmaker: "fortuna", enabled: true, protocol: "socks5h", host: "127.0.0.1", port: 3128, username: null });
assert.deepEqual(
  buildProxyPayload("nike", { enabled: false, protocol: "http", host: "", port: "", username: " u ", password: "secret", clearCredentials: true }),
  { bookmaker: "nike", enabled: false, protocol: "http", host: "", port: null, username: "u", password: "secret", clear_credentials: true });
for (const port of ["9090o", "host:9090", "-1", "1e3"]) {
  assert.equal(JSON.parse(JSON.stringify(buildProxyPayload("nike", { port }))).port, port);
}
assert.equal(buildProxyPayload("nike", { port: " " }).port, null);
assert.throws(() => buildProxyPayload("bad key!", {}), TypeError);
assert.throws(() => buildProxyPayload("x", {}), TypeError);

// 2) GET validácia: len identita riadka je povinná
const rows = [
  { bookmaker: "fortuna", enabled: true, protocol: "http", host: "127.0.0.1", port: 3128, has_credentials: true, effective_route: "http://127.0.0.1:3128" },
  { bookmaker: "tipos", enabled: false, protocol: "direct", has_credentials: false, effective_route: "blocked:proxy_required" },
];
assert.deepEqual(proxyRows({ bookmakers: rows }), rows);
assert.throws(() => proxyRows({}), TypeError);
assert.throws(() => proxyRows({ bookmakers: [{ protocol: "http" }] }), TypeError);

// 3) formátovanie testu a chýb
assert.equal(formatTestResult(null), "zatiaľ netestované");
assert.match(formatTestResult({ ok: true, latency_ms: 12, tested_at: 1700000000 }), /^OK \(12 ms\)/);
assert.match(formatTestResult({ ok: false, error: "proxy_timeout" }), /Čas spojenia/);
assert.doesNotMatch(formatTestResult({ ok: false, detail:"PRIVATE_DETAIL", error:"PRIVATE_ERROR" }), /PRIVATE/);
assert.equal(proxyErrorText({ error: "proxy_host_required", detail: "PRIVATE_DETAIL" }, 400), "Zadajte adresu proxy.");
assert.match(proxyErrorText(null, 503), /HTTP 503/);

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.style = {}; this.value = ""; }
  append(...kids) { this.children.push(...kids); }
  appendChild(kid) { this.append(kid); }
  replaceChildren(...kids) { this.children = kids; }
  remove() { this.children = []; }
  setAttribute(key, value) { this[key] = value === "" ? true : value; }
  addEventListener(key, callback) { this[key] = callback; }
  get text() { return this.children.map(k => k.text ?? k).join(""); }
  all(tag) { return [this, ...this.children.flatMap(k => k.all?.(tag) || [])].filter(k => k.tag === tag); }
}

test("operator tests unchecked proxy; resume confirms permission and sends only the saved revision", async () => {
  globalThis.Node = Element;
  globalThis.document = {
    querySelector: () => null, createElement: tag => new Element(tag),
    createElementNS: (_, tag) => new Element(tag), createTextNode: s => s,
  };
  globalThis.location = { protocol: "https:", origin: "https://local.invalid" };
  const root = new Element("root"), posts = [];
  const close = mountOperatorProxy(root, {
    operator: true,
    fetchGet: async () => ({ config_path: "/hidden/config", bookmakers: [
      { bookmaker: "nike", protocol: "http", enabled: false, host: "hidden.invalid", config_revision: "form" },
      { bookmaker: "monacobet", enabled: true, active_restriction: "ACCESS-STOP", resume_allowed: true, revision: "123" },
    ] }),
    fetchPost: async (url, body) => {
      posts.push([new URL(url).pathname, body]);
      return { ok: false, error: "proxy_auth_required_407", detail:"PRIVATE_DETAIL" };
    },
  });
  await Promise.resolve();
  assert.match(root.text, /HTTP.*nešifrovan/i);
  assert.doesNotMatch(root.text, /hidden/);
  assert.deepEqual(root.all("select").map(s => s.value), ["http", "https"]);
  assert.ok(!root.all("input").some(i => i.value === "hidden.invalid"));
  const buttons = root.all("button");
  await buttons.find(b => /testovať/i.test(b.text)).click();
  assert.equal(posts[0][1].enabled, false); // Preserve edits. The test endpoint always probes via proxy.
  assert.equal(posts[0][1].config_revision, "form");
  await buttons.find(b => /uložiť/i.test(b.text)).click();
  assert.equal(posts[1][1].config_revision, "form");
  const resume = buttons.find(b => /obnoviť/i.test(b.text));
  globalThis.confirm = message => { assert.match(message, /prístup.*povolen/i); return false; };
  await resume.click();
  assert.equal(posts.length, 2);
  globalThis.confirm = () => true;
  await resume.click();
  assert.deepEqual(posts[2], ["/api/proxies/resume", { bookmaker: "monacobet", confirmed: true, revision: "123" }]);
  assert.match(root.text, /407/);
  assert.doesNotMatch(root.text, /PRIVATE_DETAIL/);
  close();
});
