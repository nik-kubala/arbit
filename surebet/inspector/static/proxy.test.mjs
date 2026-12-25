import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

test("classic proxy form tests unchecked proxy and reports saved-route resume errors", async () => {
  const controls = {}, posts = [];
  const card = {
    getAttribute: () => "monacobet",
    querySelector: selector => controls[selector] ??= {
      value: "", checked: false, addEventListener(_, fn) { this.click = () => fn({ currentTarget: this }); },
    },
  };
  const app = { querySelectorAll: () => [card] };
  let permitted = false;
  const context = {
    window: { addEventListener() {} },
    confirm(message) { assert.match(message, /prístup.*povolen/i); return permitted; },
    async fetch(url, opts) {
      if (opts.method === "POST") {
        posts.push([url, JSON.parse(opts.body)]);
        return { ok: false, json: async () => ({ detail: "Overenie zlyhalo: 407" }) };
      }
      return { ok: true, json: async () => ({ config_path: "/hidden/config", bookmakers: [
        { bookmaker: "monacobet", active_restriction: "ACCESS-STOP", resume_allowed: true,
          revision: "saved", config_revision: "form", host: "hidden.invalid", username: "hidden-user" },
      ] }) };
    },
  };
  runInNewContext(readFileSync(new URL("./proxy.js", import.meta.url), "utf8"), context);
  await context.window.renderProxyView(app);
  assert.doesNotMatch(app.innerHTML, /hidden/);
  assert.match(app.innerHTML, /<select data-f="protocol">\s*<option value="https"/);
  assert.match(app.innerHTML, /HTTP.*nešifrovan/i);
  await controls["[data-proxy-test]"].click();
  assert.equal(posts[0][1].enabled, false); // Preserve edits. The test endpoint always probes via proxy.
  assert.equal(posts[0][1].config_revision, "form");
  await controls["[data-proxy-save]"].click();
  assert.equal(posts[1][1].config_revision, "form");
  await controls["[data-proxy-resume]"].click();
  assert.equal(posts.length, 2);
  permitted = true;
  await controls["[data-proxy-resume]"].click();
  assert.deepEqual(posts[2], ["/api/proxies/resume", { bookmaker: "monacobet", confirmed: true, revision: "saved" }]);
  assert.match(controls["[data-proxy-status]"].textContent, /407/);
});
