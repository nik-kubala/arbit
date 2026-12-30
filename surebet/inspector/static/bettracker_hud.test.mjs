// Offline: fragment z HUD → ručný formulár → dialóg pred zápisom.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { beforeEach, test } from "node:test";
import { createContext, runInContext } from "node:vm";

const source = readFileSync(new URL("./bettracker.js", import.meta.url), "utf8");
const legs = [
  ["FortunaSK", "prematch", "11", "12", "13", "home", 2.1, "Aurelia - Borealis", "Víťaz", "1", 1800003600, "Liga"],
  ["NikeSK", "prematch", "21", "22", "49", "away", 2.1, "Borealis – Aurelia", "Víťaz", "Borealis", 1800003600, "Liga"],
];

beforeEach((t) => {
  const nodes = new Map();
  const document = {
    addEventListener(type, fn) { this[type] = fn; },
    getElementById(id) { return this.querySelector("#" + id); },
    querySelector(selector) {
      if (!nodes.has(selector)) nodes.set(selector, {
        value: "", innerHTML: "", dataset: {}, focus() {}, scrollIntoView() {}, setAttribute() {},
        querySelectorAll: () => [], querySelector: () => null,
        addEventListener(type, fn) { this[type] = fn; },
      });
      return nodes.get(selector);
    },
  };
  const ctx = createContext({
    document, location: { hash: "" }, history: {}, window: { addEventListener() {} },
    setTimeout, clearTimeout, fetch: t.mock.fn(() => assert.fail("Sieť je v teste zakázaná")),
  });
  runInContext(source + "\nglobalThis.state = S;", ctx);
  t.app = ctx;
});

for (const [label, index, change] of [
  ["rovnaké poradie", 0, {}],
  ["opačné poradie", 1, {}],
  ["pomlčky v menách", 1, { 7: "Borealis – Sever - Aurelia – Juh" }],
  ["chýbajúci názov", 1, { 7: null }],
  ["chýbajúci výber", 1, { 9: null }],
  ["chýbajúci výsledok", 1, { 5: null }],
  ["neplatný výsledok", 1, { 5: ["home"] }],
  ["výsledok bez strany", 1, { 5: "over", 9: "Viac ako 2,5" }],
]) {
  test(`HUD: ${label} – natívne údaje ostávajú oddelené od poradia zápasu`, async ({ app }) => {
    const pair = structuredClone(legs);
    const selected = Object.assign(pair[index], change);
    app.location.hash = "#bt=" + encodeURIComponent(JSON.stringify({
      key: "pair", inspector_since: 1800000000, index, legs: pair,
    }));
    app.state.pendingSelect = app.readFragmentIntake();
    await app.document.click({ target: { closest: (s) => s === "[data-action]" && { dataset: { action: "hud-open-external" } } } });
    const html = app.document.getElementById("external-form-slot").innerHTML;
    const fields = Object.fromEntries([...html.matchAll(/<input id="ext-([\w-]+)"([^>]*)>/g)]
      .map(([, id, attrs]) => [id, attrs.match(/\bvalue="([^"]*)"/)?.[1] ?? ""]));
    assert.deepEqual([fields.home, fields.away, fields.outcome], ["", "", ""]);
    assert.deepEqual([fields.fid, fields.mid, fields.sid], selected.slice(2, 5));
    assert.deepEqual([fields.evname, fields.mname, fields.sname, fields.desc],
      [selected[7] ?? "", "Víťaz", selected[9] ?? "", selected[9] ?? ""]);
    assert.deepEqual([fields.minor, fields.odds, fields.upper, fields.extid], ["", "", "", ""]);
    assert.match(html, /ručne[^<]*výsledok/i);
    assert.equal(app.fetch.mock.callCount(), 0);
  });
}

test("Starší objektový formát: názov udalosti a výber ostanú v natívnych poliach", ({ app }) => {
  app.location.hash = "#bt=" + encodeURIComponent(JSON.stringify({
    key: "pair", episode: 1800000000, index: 1, legs: [legs[0], {
      bookmaker: "NikeSK", source: "prematch", fixture: "21", market_id: "22", selection_id: "49",
      event_name: "Sever & Juh – A", market_name: "Víťaz", selection_name: "Sever & Juh", outcome: "away", price: 2.1,
    }],
  }));
  const leg = app.hudLeg(app.readFragmentIntake());
  const html = app.externalFormHtml({ leg });
  assert.match(html, /id="ext-evname"[^>]*value="Sever &amp; Juh – A"/);
  assert.match(html, /id="ext-sname"[^>]*value="Sever &amp; Juh"/);
  assert.doesNotMatch(html, /id="ext-(home|away|outcome)"[^>]*value="[^"]+"/);
});

test("Ručný zápis: potvrdenie ukáže obe zadané mená aj výsledok ako text a dá sa zrušiť", async ({ app }) => {
  app.state.key = true;
  app.state.accounts.set("a", { id: "a", book: "nike", alias: "test", currency: "EUR" });
  app.bindExternalForm();
  const el = (id) => app.document.getElementById(id);
  for (const [id, value] of Object.entries({
    account: "a", book: "nike", mode: "standalone", sub: "rejected", reason: "Test",
    sport: "tennis", market: "h2h", home: "A & B", away: 'C "D" – E', outcome: "away <2>",
    desc: "Borealis", "eff-at": "2026-01-02T10:00:00", "ev-at": "2026-01-02T10:00:00",
    "ev-type": "operator_receipt", "ev-ref": "test",
  })) el("ext-" + id).value = value;
  const pending = el("form-external").submit({ preventDefault() {} });
  const body = el("confirm-body").innerHTML;
  assert.match(body, /Domáci<\/dt><dd>A &amp; B<\/dd>/);
  assert.match(body, /Hostia<\/dt><dd>C &quot;D&quot; – E<\/dd>/);
  assert.match(body, /Výsledok<\/dt><dd>away &lt;2&gt;<\/dd>/);
  assert.doesNotMatch(body, /<2>/);
  assert.equal(el("confirm-ok").disabled, true);
  el("confirm-cancel").click();
  await pending;
  assert.equal(app.state.busy, false);
  assert.equal(app.fetch.mock.callCount(), 0);
});
