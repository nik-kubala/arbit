import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("./bettracker.js", import.meta.url), "utf8");

function operationHtml(tickets, reviews, allowed_actions) {
  const view = { dataset: {}, addEventListener() {}, focus() {}, setAttribute() {} };
  const document = {
    querySelector: () => view,
    querySelectorAll: () => [], getElementById: () => null, addEventListener() {},
  };
  const op = { id: "op", tickets, reviews, allowed_actions, plans: [], origin: "external" };
  runInNewContext(source + `\nS.view = "operation"; S.op = op; renderOperationDetail();`, {
    document, op, location: { hash: "" }, history: {}, window: { addEventListener() {} }, setTimeout, clearTimeout,
    fetch: () => assert.fail("Sieť je v teste zakázaná"),
  });
  return view.innerHTML;
}

const ticket = { id: "a", ordinal: 0, native: { bookmaker: "fortuna" }, submission: "rejected" };
const review = { id: "ra", ticket: "a", reason: "unknown" };

test("Pri rozpore ostáva aj bez revízie viditeľné varovanie a prístup k auditu", () => {
  const html = operationHtml([{ ...ticket, submission_conflict: true }], [], []);
  assert.match(html, /role="alert"[^>]*>[^<]*účtovn/i);
  assert.match(html, /data-action="open-audit-op"/);
  assert.match(html, /data-action="close-op"[^>]*disabled/);
  assert.doesNotMatch(html, /data-form="correct"|data-action="open-external-op"/);
});

test("Povolenie na druhej nohe nesprístupní revíziu ani verdikt spornej nohy", () => {
  const html = operationHtml([
    { ...ticket, submission: "unknown", submission_conflict: true },
    { ...ticket, id: "b", ordinal: 1 },
    { ...ticket, id: "c", ordinal: 2, submission: "unknown" },
  ], [review, { ...review, id: "rb", ticket: "b" }], ["resolve_review", "accept"]);
  assert.doesNotMatch(html, /data-form="resolve_review" data-review="ra"|data-form="accept" data-ticket="a"/);
  assert.match(html, /data-form="resolve_review" data-review="rb"/);
  assert.match(html, /data-form="accept" data-ticket="c"/);
});

test("Pri aktívnom čiastočnom odpise nesmie formulár obísť povolené akcie", () => {
  const html = operationHtml([{ ...ticket, submission: "accepted" }], [{ ...review, reason: "reopen_partial" }], []);
  assert.doesNotMatch(html, /data-form="resolve_review"/);
  assert.match(html, /data-form="correct"/);
});
