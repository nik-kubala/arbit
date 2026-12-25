// Node unit tests for the EUR ledger readiness logic of the BetTracker v2 panel.
// Mirrors PilotLedgerBridge.live_blockers (surebet/execution/pilot_ledger.py):
// same gate codes, same order, same max-age rule (policy max_balance_age_s, else 24 h).
// Run: node --test surebet/inspector/redesign/static/bettracker_eur_ledger.node-test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(HERE, "bettracker_eur_ledger.js"), "utf8");
new Function(src)();
const L = globalThis.BTEurLedger;

const NOW = 1_800_000_000_000_000; // µs
const H = 3_600_000_000; // 1 h in µs
const DAY = 86_400 * 1_000_000;

function acct(over = {}) {
  return {
    id: "a-1", book: "fortuna", alias: "hlavne", currency: "EUR", scale: 2,
    status: "active", reconciled_us: NOW - H, rules: { max_balance_age_s: 86_400 },
    ...over,
  };
}

test("exposes the EUR scale-2 contract", () => {
  assert.equal(L.EUR, "EUR");
  assert.equal(L.SCALE, 2);
  assert.equal(L.DEFAULT_MAX_AGE_US, DAY);
});

test("missing when no open EUR scale-2 account exists", () => {
  const st = L.bookStatus([], "fortuna", NOW);
  assert.deepEqual(st.blockers, ["missing"]);
  assert.equal(st.state, "missing");
  assert.equal(st.account, null);
  assert.equal(st.ambiguous, false);
});

test("closed, non-EUR, wrong-scale and other-book accounts do not count", () => {
  const accounts = [
    acct({ id: "c", status: "closed" }),
    acct({ id: "usd", currency: "USD" }),
    acct({ id: "s0", scale: 0 }),
    acct({ id: "other", book: "nike" }),
  ];
  const st = L.bookStatus(accounts, "fortuna", NOW);
  assert.deepEqual(st.blockers, ["missing"]);
  assert.equal(st.account, null);
});

test("ambiguous: two open EUR scale-2 accounts count as missing", () => {
  const st = L.bookStatus([acct({ id: "x" }), acct({ id: "y", alias: "b" })], "fortuna", NOW);
  assert.deepEqual(st.blockers, ["missing"]);
  assert.equal(st.ambiguous, true);
  assert.equal(st.account, null);
});

test("ready when active with a fresh reconciliation", () => {
  const st = L.bookStatus([acct()], "fortuna", NOW);
  assert.deepEqual(st.blockers, []);
  assert.equal(st.state, "ready");
  assert.equal(st.account.id, "a-1");
  assert.equal(st.ambiguous, false);
});

test("not_active for a non-active account, gate order preserved", () => {
  assert.deepEqual(L.accountBlockers(acct({ status: "paused" }), NOW), ["not_active"]);
  assert.deepEqual(L.accountBlockers(acct({ status: "reconcile" }), NOW), ["not_active"]);
  assert.deepEqual(
    L.accountBlockers(acct({ status: "paused", reconciled_us: null }), NOW),
    ["not_active", "not_reconciled"],
  );
});

test("not_reconciled when reconciled_us is missing or not an integer", () => {
  assert.deepEqual(L.accountBlockers(acct({ reconciled_us: null }), NOW), ["not_reconciled"]);
  assert.deepEqual(L.accountBlockers(acct({ reconciled_us: undefined }), NOW), ["not_reconciled"]);
  assert.deepEqual(L.accountBlockers(acct({ reconciled_us: 1.5 }), NOW), ["not_reconciled"]);
});

test("stale beyond the policy max_balance_age_s, fresh exactly at the limit", () => {
  const old = acct({ reconciled_us: NOW - 2 * DAY, rules: { max_balance_age_s: 86_400 } });
  assert.deepEqual(L.accountBlockers(old, NOW), ["stale"]);
  const edge = acct({ reconciled_us: NOW - DAY, rules: { max_balance_age_s: 86_400 } });
  assert.deepEqual(L.accountBlockers(edge, NOW), []);
});

test("stale when the reconciliation is future-dated", () => {
  assert.deepEqual(L.accountBlockers(acct({ reconciled_us: NOW + H }), NOW), ["stale"]);
});

test("default 24 h max age when the account has no policy rules", () => {
  assert.deepEqual(L.accountBlockers(acct({ rules: null, reconciled_us: NOW - 23 * H }), NOW), []);
  assert.deepEqual(L.accountBlockers(acct({ rules: null, reconciled_us: NOW - 25 * H }), NOW), ["stale"]);
  assert.deepEqual(L.accountBlockers(acct({ rules: undefined, reconciled_us: NOW - 25 * H }), NOW), ["stale"]);
  assert.equal(L.maxAgeUs({ rules: null }), DAY);
  assert.equal(L.maxAgeUs({}), DAY);
});

test("invalid policy max_balance_age_s falls back to the 24 h default", () => {
  for (const bad of [0, -5, "3600", 1.5, null, undefined, true]) {
    assert.equal(L.maxAgeUs({ rules: { max_balance_age_s: bad } }), DAY);
  }
  assert.equal(L.maxAgeUs({ rules: { max_balance_age_s: 3600 } }), 3_600_000_000);
});

test("bookStatus returns the unique candidate with its blockers", () => {
  const a = acct({ status: "reconcile", reconciled_us: null });
  const st = L.bookStatus([a], "fortuna", NOW);
  assert.equal(st.account, a);
  assert.equal(st.state, "not_active");
  assert.deepEqual(st.blockers, ["not_active", "not_reconciled"]);
});

test("stale and not_active combine in gate order", () => {
  const a = acct({ status: "paused", reconciled_us: NOW - 2 * DAY });
  assert.deepEqual(L.accountBlockers(a, NOW), ["not_active", "stale"]);
});

test("panel wiring: mounts into the accounts view with per-book gate states and controls", () => {
  // Stub the bettracker.js client globals the panel reuses, plus a minimal document.
  const accounts = new Map([
    ["acc-f", acct({ id: "acc-f", book: "fortuna" })], // ready
    ["acc-t", acct({ id: "acc-t", book: "tipos", status: "reconcile", reconciled_us: null })], // not_active + not_reconciled
  ]);
  const eur_books = ["fortuna", "nike", "tipos", "synottip", "monacobet", "tipsport"]
    .map(book => ({book, label: book === "synottip" ? "SYNOTtip" : "book:" + book}));
  globalThis.S = { overview: { as_of_us: NOW, eur_books }, accounts, view: "accounts" };
  globalThis.esc = (v) => String(v ?? "");
  globalThis.acctLabel = (id) => "acct:" + id;
  globalThis.fmtUs = (us) => "us:" + us;
  globalThis.bookLabel = (k) => "book:" + k;
  globalThis.disAttr = () => "";
  globalThis.moneyGroup = (id) => '<input id="' + id + '" value="">';
  globalThis.datetimeField = (id) => '<input id="' + id + '">';
  globalThis.evidenceFields = (p) => '<div data-ev="' + p + '"></div>';
  let rendered = 0;
  globalThis.renderAccounts = function () { rendered += 1; };
  let panelHtml = null;
  const viewEl = { prepend(el) { panelHtml = el.innerHTML; } };
  globalThis.document = {
    getElementById(id) { return id === "view" ? viewEl : null; },
    createElement() {
      return { id: "", className: "", innerHTML: "", querySelectorAll() { return []; } };
    },
  };
  new Function(src)(); // second load: document present -> wraps renderAccounts
  assert.equal(typeof globalThis.renderAccounts, "function");
  globalThis.renderAccounts();
  assert.equal(rendered, 1);
  assert.ok(panelHtml, "panel HTML was mounted");
  assert.ok(panelHtml.includes("EUR ledger"), "panel heading present");
  assert.ok(panelHtml.includes("pripravené pre LIVE"), "fortuna shown ready");
  assert.ok(panelHtml.includes("chýba EUR konto"), "missing books shown");
  assert.ok(panelHtml.includes("konto nie je aktívne"), "tipos shown not active");
  const count = (needle) => panelHtml.split(needle).length - 1;
  assert.equal(count('data-eur-form="init"'), 4, "init form for each book without an account");
  assert.equal(count('data-eur-form="reconcile"'), 1, "reconcile form for the unreconciled account");
  assert.equal(count('data-eur-form="activate"'), 1, "activate form for the inactive account");
  assert.ok(panelHtml.includes('id="eur-stmt-acc-t"'), "reconcile form has the statement input");
  assert.ok(!/"value="[0-9]/.test(panelHtml), "no amount is prefilled anywhere in the panel");
  S.overview.eur_books = [eur_books[4], eur_books[3]];
  globalThis.renderAccounts();
  assert.equal(count('data-eur-form="init"'), 2);
  assert.ok(panelHtml.includes("SYNOTtip"));
  assert.ok(panelHtml.indexOf("book:monacobet") < panelHtml.indexOf("SYNOTtip"));
  assert.ok(!panelHtml.includes("book:fortuna"));
  delete S.overview.eur_books;
  globalThis.renderAccounts();
  assert.equal(count("data-eur-form"), 0);
  assert.ok(panelHtml.includes('role="alert"'));
  delete globalThis.document;
});
