import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const app = readFileSync(new URL("./app.js", import.meta.url), "utf8");
const document = Object.assign(new EventTarget(), {
  head: { insertAdjacentHTML() {} },
  querySelector: s => ["#tabs", "#clock"].includes(s) ? new EventTarget() : null,
  querySelectorAll: () => [],
});
const badges = runInNewContext(`${app}\nproofBadges`, {
  document, window: new EventTarget(), setInterval() {}, fetch: () => new Promise(() => {}),
});
const row = {
  live: false, settlement: "verified", settlement_status: "compatible",
  settlement_tiers: { completed: "verified", postponement: "unverified" },
  settlement_warning: "Skreč <b>& nenastúpenie</b>", settlement_warning_reason: "minimálne trvanie",
};

test("Classic: completed rules and escaped retirement warning are both visible", () => {
  const html = badges(row, true);
  assert.match(html, /Pravidlá dohraného zápasu zhodné/);
  assert.match(html, /<span class="tag warn"[^>]*>[^<]*Skreč &lt;b&gt;&amp; nenastúpenie&lt;\/b&gt;/);
  assert.doesNotMatch(html, /<b>/);
  assert.match(html, /Odklad a prerušenie: neoverené/);
});

test("Classic: conflict takes precedence, no exception for clean or live rows", () => {
  const conflict = badges({ ...row, settlement_status: "incompatible" }, true);
  assert.match(conflict, /Nekompatibilné pravidlá/);
  assert.doesNotMatch(conflict, /Skreč|Pravidlá dohraného zápasu zhodné/);
  assert.doesNotMatch(badges({ ...row, settlement_warning: null, settlement_warning_reason: null }, true), /Skreč/);
  assert.doesNotMatch(badges({ ...row, live: true }, true), /Skreč/);
});
