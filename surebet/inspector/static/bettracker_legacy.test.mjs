// Reálny klient a potvrdzovací dialóg, iba syntetický DOM a odpovede v pamäti.
import { strict as assert } from "node:assert";
import { webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { createContext, runInContext } from "node:vm";

const source = readFileSync(new URL("./bettracker.js", import.meta.url), "utf8");
const ticket = (id, changes = {}) => ({
  id, op: "op", account: "fixture", submission: "legacy_unverified", legacy_status: "unreviewed",
  result: "none", decisions: [], version: 1, op_version: 2, ...changes,
});
const target = ticket("target");
const fresh = ticket("target", { version: 4, op_version: 5 });
const other = ticket("other");
const overview = (version) => ({ control: version, accounts: [{ id: "fixture", currency: "EUR", version }] });
const page = (as_of_seq, items, next_cursor = null) => ({ as_of_seq, items, next_cursor });
const conflict = { status: 409, error: "stale_version" };
const actions = { legacy_confirm: "lg-ext-target", legacy_exclude: "lx-reason-target" };

function client(...responses) {
  const dom = new Map(), events = {}, calls = [];
  let forms = [];
  class Element {
    constructor(id = "", dataset = {}) {
      Object.assign(this, { id, dataset, value: "", handlers: {}, elements: [], type: "text" });
    }
    setAttribute() {}
    removeAttribute() {}
    focus() {}
    addEventListener(name, fn) { this.handlers[name] = fn; }
    matches(sel) { return sel === "#view input, #view select, #view textarea"; }
    closest(sel) {
      if (sel === "#legacy-slot" && this.form) return dom.get("legacy-slot");
      if (sel === "[data-action]" && this.dataset.action) return this;
      return null;
    }
    querySelector(sel) {
      if (this.id === "legacy-slot") {
        const row = sel.match(/^\[data-lg-(decisions|credits)="(.+)"\]$/);
        if (row) return forms.find(f => f.dataset.ticket === row[2]).querySelector(`[data-lg-${row[1]}]`);
      }
      if (sel === "[data-lg-decisions]" || sel === "[data-lg-credits]") {
        this.boxes ??= {};
        return this.boxes[sel] ??= Object.assign(new Element(), { form: this });
      }
      return null;
    }
    querySelectorAll(sel) {
      if (this.id === "legacy-slot") return forms.filter(f => sel === `[data-form='${f.dataset.form}']`);
      if (sel === "[data-lgd-result]") return this.elements.filter(el => "lgdResult" in el.dataset);
      if (sel === "[data-lgc-cost]") return this.elements.filter(el => "lgcCost" in el.dataset);
      return [];
    }
    insertAdjacentHTML(where, html) {
      assert.equal(where, "beforeend");
      for (const [, tag, attrs] of html.matchAll(/<(input|select) ([^>]*)>/g)) {
        const el = new Element(attrs.match(/\bid="([^"]+)"/)?.[1]);
        el.form = this.form ?? this;
        el.type = tag === "select" ? "select-one" : attrs.match(/type="([^"]+)"/)?.[1] ?? "text";
        el.value = attrs.match(/value="([^"]+)"/)?.[1] ?? "";
        const data = attrs.match(/data-(lg[dc])-([a-z]+)="(\d+)"/);
        if (data) el.dataset[data[1] + data[2][0].toUpperCase() + data[2].slice(1)] = data[3];
        this.elements.push(el);
        if (this.form) this.form.elements.push(el);
      }
    }
    set innerHTML(html) {
      if (this.id === "view") {
        forms = [];
        for (const id of ["ticket-filters", "legacy-slot"]) {
          dom.delete(id);
          if (html.includes(`id="${id}"`)) dom.set(id, new Element(id));
        }
      }
      if (this.id !== "legacy-slot") return;
      forms = [];
      for (const [, action, ticket, body] of html.matchAll(/<form [^>]*data-form="([^"]+)" data-ticket="([^"]+)">([\s\S]*?)<\/form>/g)) {
        const form = new Element("", { form: action, ticket });
        forms.push(form);
        form.insertAdjacentHTML("beforeend", body);
      }
    }
  }
  const fields = () => forms.flatMap(form => form.elements);
  const field = id => fields().find(el => el.id === id);
  function get(id) {
    if (field(id)) return field(id);
    if (!dom.has(id) && !["legacy-slot", "ticket-filters"].includes(id)) dom.set(id, new Element(id));
    return dom.get(id) ?? null;
  }
  const document = {
    body: new Element(), getElementById: id => field(id) ?? dom.get(id) ?? null,
    addEventListener(type, cb) { (events[type] ??= []).push(cb); },
    querySelector: sel => get(sel.slice(1)),
    querySelectorAll: sel => sel === "#view [data-edited]" ? fields().filter(el => el.dataset.edited) : [],
  };
  const ctx = createContext({
    document, location: { hash: "", pathname: "/", search: "" }, history: {}, Intl, URLSearchParams,
    crypto: webcrypto, AbortController, setTimeout, clearTimeout, clearInterval() {}, addEventListener() {},
    CSS: { escape: String },
    async fetch(url, { method, body }) {
      const [path, query] = url.split("?");
      calls.push({ method, path, query: Object.fromEntries(new URLSearchParams(query)), body: body && JSON.parse(body) });
      const next = responses.shift();
      const data = await (typeof next === "function" ? next() : next);
      if (!data || data instanceof Error) throw new Error("offline");
      const status = data.status ?? 200;
      return { status, ok: status === 200, json: async () => structuredClone(data) };
    },
  });
  ctx.window = ctx;
  runInContext(source, ctx);
  const state = runInContext("S", ctx);
  state.key = true;
  state.view = "tickets";
  function edit(id, value) {
    const el = typeof id === "string" ? get(id) : id;
    el.value = value;
    for (const handler of events.input) handler({ target: el });
    if (el.id.startsWith("f-")) get("ticket-filters").handlers.input?.({ target: el });
  }
  const posts = () => calls.filter(c => c.method === "POST").map(c => c.body);
  async function confirm(done, stop = false) {
    const before = posts().length;
    const ok = get("confirm-ok"), check = get("confirm-check");
    assert.equal(get("confirm-overlay").hidden, false);
    assert.equal(ok.disabled, true);
    assert.equal(posts().length, before);
    check.checked = true;
    if (stop) {
      check.handlers.change();
      assert.equal(ok.disabled, true);
      get("stop-reason").value = "kontrola";
    }
    check.handlers.change();
    assert.equal(ok.disabled, false);
    ok.handlers.click();
    await done;
    assert.equal(posts().length, before + 1);
  }
  function submit(action, ticket = "target") {
    const form = forms.find(f => f.dataset.form === action && f.dataset.ticket === ticket);
    return confirm(form.handlers.submit({ preventDefault() {} }));
  }
  const click = action => Promise.all(events.click.map(fn => fn({ target: new Element("", { action }) })));
  const more = () => click("tickets-more");
  function add(action) {
    const button = new Element("", { action, ticket: "target" });
    button.form = field(actions.legacy_confirm).form;
    button.closest = sel => ["[data-action]", `[data-action='${action}']`].includes(sel) ? button : null;
    get("legacy-slot").handlers.click({ target: button });
  }
  return { ctx, state, calls, field, get, edit, submit, posts, more, add, click, confirm };
}

const reason = actions.legacy_exclude;

for (const action of ["legacy_exclude", "legacy_confirm", "stop", "record_external"]) {
  test(`R1: ${action} – 409 zachová upravené vstupy oboch tiketov na prvej strane`, async () => {
    const retry = action.startsWith("legacy_");
    const app = client(overview(1), page(10, [target, other]),
      ...(retry ? [new Error(), { status: 404 }, { status: 404 }] : []),
      conflict, overview(3), page(20, [other, fresh]));
    await app.ctx.renderView();
    const id = actions[action] ?? reason;
    app.edit(id, "prvý");
    app.edit("lg-ext-other", "druhý");
    if (retry) {
      await app.submit(action);
      assert.equal(app.posts().length, 1);
      assert.equal(app.calls.at(-1).query.request_id, app.posts()[0].request_id);
      await app.click("unknown-retry");
      assert.deepEqual(app.posts()[1], app.posts()[0]);
    } else if (action === "stop") {
      await app.confirm(app.get("stop-btn").handlers.click(), true);
    } else {
      await app.confirm(app.ctx.sendCommand(action, { account: "fixture" }));
    }
    assert.equal(app.posts().length, retry ? 2 : 1);
    assert.equal(app.posts()[0].action, action);
    assert.equal(app.state.ticketAsOf, 20);
    assert.deepEqual([app.field(id).value, app.field("lg-ext-other").value], ["prvý", "druhý"]);
    assert.equal(app.field("lx-reason-other").value, "");
  });
}

test("R1: po ručnom zopakovaní 409 vráti vstup až na ďalšiu stranu rovnakej identity", async () => {
  const app = client(overview(1), page(10, [other], "old"), page(10, [target]),
    new Error(), { status: 404 }, { status: 404 }, conflict, overview(3), page(20, [other], "new"), page(20, [fresh]));
  await app.ctx.renderView();
  await app.more();
  app.edit(reason, "upravené");
  await app.submit("legacy_exclude");
  await app.click("unknown-retry");
  assert.equal(app.field(reason), undefined);
  assert.deepEqual(app.posts()[1], app.posts()[0]);
  await app.more();
  assert.equal(app.field(reason).value, "upravené");
  assert.equal(app.posts().length, 2);
});

test("R1: po ručnom zopakovaní neobnoví úpravy po zmene konta ani pri rozhodnutí", async () => {
  const app = client(overview(1), page(10, [target, other]), new Error(), { status: 404 }, { status: 404 }, conflict,
    { control: 7, accounts: [{ id: "fixture", version: 7 }, { id: "changed", version: 7 }] },
    page(20, [ticket("target", { account: "changed" }), ticket("other", { legacy_status: "confirmed" })]));
  await app.ctx.renderView();
  app.edit(reason, "upravené");
  app.edit("lg-ext-other", "iné");
  await app.submit("legacy_exclude");
  await app.click("unknown-retry");
  assert.equal(app.field(reason).value, "");
  assert.equal(app.field("lg-ext-other"), undefined);
  assert.deepEqual(app.posts()[1], app.posts()[0]);
});

test("R1: oneskorená odpoveď na ručné zopakovanie nezasiahne do novej relácie", async () => {
  const sent = Promise.withResolvers(), delayed = Promise.withResolvers();
  const app = client(overview(1), page(10, [target]), new Error(), { status: 404 }, { status: 404 },
    () => { sent.resolve(); return delayed.promise; }, overview(7), page(30, [fresh]));
  await app.ctx.renderView();
  app.edit(reason, "pôvodné");
  await app.submit("legacy_exclude");
  const retry = app.click("unknown-retry");
  await sent.promise;
  app.ctx.lock();
  app.state.key = true;
  await app.ctx.renderView();
  app.edit(reason, "nové");
  delayed.resolve(conflict);
  await retry;
  assert.equal(app.get("banner").textContent, "");
  assert.equal(app.field(reason).value, "nové");
  assert.equal(app.posts().length, 2);
});

test("R1: 409 po odchode a návrate oznámi nezapísanie bez prepisu nového formulára", async () => {
  const sent = Promise.withResolvers(), delayed = Promise.withResolvers();
  const app = client(overview(1), page(10, [target]), () => { sent.resolve(); return delayed.promise; },
    overview(7), page(30, [fresh]), overview(8), page(40, [fresh]));
  await app.ctx.renderView();
  app.edit(reason, "staré");
  const pending = app.submit("legacy_exclude");
  await sent.promise;
  app.state.view = "accounts";
  app.state.view = "tickets";
  await app.ctx.renderView();
  app.edit(reason, "nové");
  delayed.resolve(conflict);
  await pending;
  assert.match(app.get("banner").textContent, /nič sa nezapísalo/i);
  assert.equal(app.field(reason).value, "nové");
  assert.equal(app.calls.length, 5);
});

test("R1: súbežné filtrovanie po 409 zachová nový prehľad a verzie pri ďalšom potvrdení", async () => {
  const fetching = Promise.withResolvers(), delayed = Promise.withResolvers();
  const app = client(overview(1), page(10, [target]), conflict,
    () => { fetching.resolve(); return delayed.promise; }, page(20, [fresh]), { status: 422 });
  await app.ctx.renderView();
  app.edit(reason, "staré");
  const pending = app.submit("legacy_exclude");
  await fetching.promise;
  app.edit("f-sport", "tennis");
  const filtering = app.ctx.renderTickets();
  delayed.resolve(overview(7));
  await Promise.all([pending, filtering]);
  assert.deepEqual(app.calls.at(-1).query, { sport: "tennis", limit: "50" });
  assert.equal(app.field(reason).value, "");
  app.edit(reason, "nové");
  await app.submit("legacy_exclude");
  assert.deepEqual(app.posts()[1].expected, { op: 5, ticket: 4, accounts: { fixture: 7 }, control: 7 });
});

test("R1: po zlyhaní opätovného otvorenia Tiketov funguje stránkovanie aj ďalšia 409", async () => {
  const app = client(overview(1), page(10, [target], "next"), new Error(), page(10, [other]),
    conflict, overview(3), page(20, [fresh]));
  await app.ctx.renderView();
  await app.ctx.renderView().catch(e => assert.equal(e.message, "offline"));
  await app.more();
  assert.deepEqual(app.calls.at(-1).query, { cursor: "next", limit: "50", as_of_seq: "10" });
  app.edit(reason, "upravené");
  await app.submit("legacy_exclude");
  assert.equal(app.field(reason).value, "upravené");
});

test("R1: po chybe načítania ďalšej strany ostane viditeľná práca aj pôvodný kurzor", async () => {
  const app = client(overview(1), page(10, [target], "next"), new Error(), page(10, [other]));
  await app.ctx.renderView();
  app.edit(reason, "upravené");
  const filters = app.get("ticket-filters");
  await app.more();
  assert.equal(app.get("ticket-filters"), filters);
  assert.equal(app.field(reason).value, "upravené");
  await app.more();
  assert.deepEqual(app.calls.at(-1).query, { cursor: "next", limit: "50", as_of_seq: "10" });
  assert.equal(app.field(reason).value, "upravené");
});

for (const retry of [false, true]) {
  test(`po úspešnom ${retry ? "opakovanom" : "priamom"} zápise neostane starý formulár ani pri výpadku GET`, async () => {
    const app = client(overview(1), page(10, [target], "next"),
      ...(retry ? [new Error(), { status: 404 }, { status: 404 }] : []), { status: 200 }, new Error());
    await app.ctx.renderView();
    app.edit(reason, "vybavené");
    await app.submit("legacy_exclude");
    if (retry) await app.click("unknown-retry");
    assert.equal(app.field(reason), undefined);
    const count = app.calls.length;
    await app.more();
    assert.equal(app.calls.length, count);
    assert.equal(app.posts().length, retry ? 2 : 1);
  });
}

test("R1: dočasná úprava filtra nemení identitu viditeľných polí pri 409", async () => {
  const app = client(overview(1), page(10, [target]), conflict, overview(3), page(20, [fresh]));
  await app.ctx.renderView();
  app.edit(reason, "upravené");
  app.edit("f-sport", "tennis");
  app.edit("f-sport", "");
  await app.submit("legacy_exclude");
  assert.equal(app.field(reason).value, "upravené");
  assert.match(app.get("banner").textContent, /nič sa nezapísalo/i);
});

async function waiting(...responses) {
  const app = client(overview(1), page(10, [target]), conflict, overview(3), page(20, [other], "next"), ...responses);
  await app.ctx.renderView();
  app.edit(reason, "upravené");
  await app.submit("legacy_exclude");
  assert.equal(app.field(reason), undefined);
  return app;
}

test("409: aj pri presune na prvú stranu sa obnovia iba upravené polia", async () => {
  const app = client(overview(1), page(10, [other], "old"), page(10, [target]), conflict, overview(3), page(20, [fresh]));
  await app.ctx.renderView();
  await app.more();
  app.edit(reason, "upravené");
  app.field("lx-ev-target-ref").value = "bez úpravy";
  await app.submit("legacy_exclude");
  assert.equal(app.field(reason).value, "upravené");
  assert.equal(app.field("lx-ev-target-ref").value, "");
  assert.equal(app.field(actions.legacy_confirm).value, "");
});

for (const [label, rows] of [
  ["iné konto", [ticket("target", { account: "changed" })]],
  ["iná operácia", [ticket("target", { op: "changed" })]],
  ["rozhodnutie", [ticket("target", { decisions: [{ result: "lost" }] })]],
  ["duplicitné ID", [fresh, fresh]],
  ["iné ID", [ticket("target-2")]],
  ["vybavený tiket", [ticket("target", { legacy_status: "excluded" })]],
]) {
  test(`409: ani na prvej strane sa vstup nevráti – ${label}`, async () => {
    const app = client(overview(1), page(10, [target]), conflict, overview(3), page(20, rows));
    await app.ctx.renderView();
    app.edit(reason, "upravené");
    await app.submit("legacy_exclude");
    assert.ok(!app.field(reason)?.value);
    assert.ok(!app.field("lx-reason-target-2")?.value);
    assert.equal(app.posts().length, 1);
  });
}

test("tickets-more: úprava počas načítavania vyhrá, duplicitný tiket vstup nedostane", async () => {
  const app = client(overview(1), page(10, [target, other], "old"), page(10, [other]));
  await app.ctx.renderView();
  app.edit(reason, "skôr");
  app.edit("lx-reason-other", "duplicitný");
  const next = app.more();
  app.edit(reason, "neskôr");
  await next;
  assert.equal(app.field(reason).value, "neskôr");
  assert.equal(app.field("lx-reason-other").value, "");
});

test("tickets-more: zachová aj editované polia pridaných rozhodnutí a platieb bez ID", async () => {
  const app = client(overview(1), page(10, [target], "next"), page(10, [other]));
  await app.ctx.renderView();
  app.add("lg-add-decision");
  app.add("lg-add-credit");
  const row = key => app.field(actions.legacy_confirm).form.elements.find(el => el.dataset[key] === "0");
  app.edit(row("lgdResult"), "lost");
  app.edit(row("lgcFee"), "rozpracované");
  app.edit("lgd-ev-target-0-ref", "syntetika");
  await app.more();
  assert.equal(row("lgdResult")?.value, "lost");
  assert.equal(row("lgcFee")?.value, "rozpracované");
  assert.equal(app.field("lgd-ev-target-0-ref").value, "syntetika");
});

for (const status of [401, 403, "lock"]) {
  test(`rozpracované vstupy po ${status} neprežijú ani neskorú odpoveď`, async () => {
    const app = await waiting(status === "lock" ? page(20, [fresh]) : { status }, overview(6), page(30, [fresh]));
    const next = app.more();
    if (status === "lock") app.ctx.lock();
    await next;
    assert.equal(app.state.key, null);
    assert.equal(app.field(reason), undefined);
    assert.equal(app.get("ticket-filters"), null);
    app.state.key = true;
    await app.ctx.renderView();
    assert.equal(app.field(reason).value, "");
  });
}

test("zmena filtra aj s návratom na pôvodnú hodnotu zruší čakajúci vstup", async () => {
  const app = await waiting(page(20, [fresh]));
  app.edit("f-sport", "tennis");
  app.edit("f-sport", "");
  await app.more();
  assert.equal(app.field(reason).value, "");
});

test("súbežná navigácia zruší starú odpoveď aj čakajúci vstup", async () => {
  const app = await waiting(page(20, [fresh]), overview(4), page(30, [fresh]));
  const next = app.more();
  app.state.view = "accounts";
  await next;
  assert.equal(app.field(reason), undefined);
  app.state.view = "tickets";
  await app.ctx.renderView();
  assert.equal(app.field(reason).value, "");
});

test("zmena filtra počas načítavania nedovolí starej strane prepísať novú", async () => {
  const response = Promise.withResolvers();
  const app = await waiting(response.promise, page(30, [fresh]));
  const next = app.more();
  app.edit("f-sport", "tennis");
  await app.ctx.renderTickets();
  response.resolve(page(20, [fresh]));
  await next;
  assert.equal(app.state.ticketAsOf, 30);
  assert.equal(app.state.ticketItems.length, 1);
  assert.equal(app.field(reason).value, "");
});

for (const reload of [false, true]) {
  test(`R2 CX-A: zmenený filter ${reload ? "po chybe GET" : "bez odoslania"} nepoužije starý kurzor`, async () => {
    const app = client(overview(1), page(10, [target], "old"), ...(reload ? [new Error()] : []), page(30, [other]));
    await app.ctx.renderView();
    app.edit(reason, "práca");
    app.edit("f-sport", "tennis");
    if (reload) await app.ctx.renderTickets();
    const count = app.calls.length;
    await app.more();
    assert.equal(app.calls.length, count);
    assert.equal(app.state.ticketItems.length, 1);
    assert.equal(app.state.ticketAsOf, 10);
    assert.equal(app.field(reason).value, "práca");
    assert.match(app.get("banner").textContent, /filter|filtrovať/i);
    await app.ctx.renderTickets();
    assert.deepEqual(app.calls.at(-1).query, { sport: "tennis", limit: "50" });
    assert.equal(app.field(reason), undefined);
    assert.equal(app.state.ticketAsOf, 30);
  });
}

test("R2 CX-A: ani zmena filtra počas GET viac nepripojí starú odpoveď", async () => {
  const delayed = Promise.withResolvers();
  const app = await waiting(delayed.promise, page(20, [fresh]));
  const loading = app.more();
  app.edit("f-sport", "tennis");
  delayed.resolve(page(20, [fresh]));
  await loading;
  assert.equal(!!app.field(reason), false);
  assert.equal(app.get("f-sport").value, "tennis");
  app.edit("f-sport", "");
  await app.more();
  assert.equal(app.field(reason).value, "");
});

for (const retry of [false, true]) {
  test(`R2 X1: výpadok po ${retry ? "opakovanom" : "priamom"} 409 počká na ručný GET a nové potvrdenie`, async () => {
    const app = client(overview(1), page(10, [other], "old"), page(10, [target]),
      ...(retry ? [new Error(), { status: 404 }, { status: 404 }] : []), conflict, overview(3),
      page(20, [other], "next"), new Error(), page(20, [ticket("middle")], "last"),
      new Error(), page(20, [fresh]), { status: 422 });
    await app.ctx.renderView();
    await app.more();
    app.edit(reason, "práca");
    app.edit("lx-ev-target-ref", "doklad");
    await app.submit("legacy_exclude");
    if (retry) await app.click("unknown-retry");
    const notices = [];
    for (const cursor of ["next", "last"]) {
      const count = app.calls.length;
      await app.more();
      assert.equal(app.calls.length, count + 1);
      assert.equal(app.field(reason), undefined);
      notices.push(app.get("banner").textContent);
      await app.more();
      assert.deepEqual(app.calls.at(-1).query, { cursor, limit: "50", as_of_seq: "20" });
      assert.deepEqual(app.calls.at(-2).query, app.calls.at(-1).query);
    }
    assert.equal(app.field(reason).value, "práca");
    assert.equal(app.field("lx-ev-target-ref").value, "doklad");
    for (const notice of notices) assert.match(notice, /vstup.*čaká/i);
    assert.match(app.get("banner").textContent, /obnoven|obnovil/i);
    assert.equal(app.posts().length, retry ? 2 : 1);
    await app.submit("legacy_exclude");
    assert.notEqual(app.posts().at(-1).request_id, app.posts()[0].request_id);
    assert.deepEqual(app.posts().at(-1).expected, { op: 5, ticket: 4, accounts: { fixture: 3 }, control: 3 });
  });
}

for (const [label, rows] of [
  ["iné konto", [ticket("target", { account: "changed" })]],
  ["iná operácia", [ticket("target", { op: "changed" })]],
  ["nepovolená akcia", [ticket("target", { allowed_actions: ["legacy_confirm"] })]],
  ["rozhodnutie", [ticket("target", { decisions: [{ result: "lost" }] })]],
  ["vybavený tiket", [ticket("target", { legacy_status: "confirmed" })]],
  ["chýba verzia", [ticket("target", { op_version: null })]],
  ["duplicita", [fresh, fresh]],
  ["koniec bez tiketu", []],
]) {
  test(`R2 X1: po výpadku zruší vstup a oznámi dôvod – ${label}`, async () => {
    const app = await waiting(new Error(), page(20, rows));
    await app.more();
    await app.more();
    assert.ok(!app.field(reason)?.value);
    assert.match(app.get("banner").textContent, /vstup.*(zrušen|neobnov)/i);
    assert.equal(app.posts().length, 1);
  });
}

for (const change of ["filter", "lock", "kurzor", "pin", "odpoveď", "HTTP", "chybný zoznam", "úspech"]) {
  test(`R2 X1: po výpadku sa čakajúci vstup už nevráti – ${change}`, async () => {
    const app = await waiting(new Error(),
      ...(change === "lock" ? [overview(4)] : []),
      ...(change === "odpoveď" ? [page(21, [fresh])] : []),
      ...(change === "HTTP" ? [{ status: 400 }] : []),
      ...(change === "chybný zoznam" ? [{ items: null }] : []),
      ...(change === "úspech" ? [{ status: 200 }, page(30, [other], "new")] : []),
      page(change === "úspech" ? 30 : 20, [fresh]));
    await app.more();
    if (change === "lock") {
      app.ctx.lock();
      app.state.key = true;
      await app.ctx.renderView();
    } else {
      if (change === "filter") {
        app.edit("f-sport", "tennis");
        assert.match(app.get("banner").textContent, /vstup.*zrušen/i);
        app.edit("f-sport", "");
      } else if (change === "úspech") {
        app.edit("lx-reason-other", "vybavené");
        await app.submit("legacy_exclude", "other");
      } else {
        const n = app.calls.length;
        if (change === "kurzor") app.state.ticketCursor = "different";
        if (change === "pin") app.state.ticketAsOf = 21;
        await app.more();
        if (change === "kurzor" || change === "pin") assert.equal(app.calls.length, n);
        assert.equal(!!app.field(reason), false);
        assert.match(app.get("banner").textContent, /vstup.*zrušen/i);
        app.state.ticketCursor = "next";
        app.state.ticketAsOf = 20;
      }
      await app.more();
    }
    assert.equal(app.field(reason).value, "");
    assert.equal(app.posts().length, change === "úspech" ? 2 : 1);
  });
}

for (const [status, error] of [[409, "invalid_transition"], [409, "external_conflict"], [422, "invalid_request"]]) {
  test(`R2 X2: ${error} pri ručnom retry zachová novšie vstupy oboch tiketov aj dôvod`, async () => {
    const sent = Promise.withResolvers(), delayed = Promise.withResolvers();
    const app = client(overview(1), page(10, [target, other]), new Error(), { status: 404 }, { status: 404 },
      () => { sent.resolve(); return delayed.promise; }, overview(7), page(20, [other, fresh]), { status: 422 });
    await app.ctx.renderView();
    app.edit(reason, "odoslané");
    app.edit("lg-ext-other", "ďalší");
    await app.submit("legacy_exclude");
    const retry = app.click("unknown-retry");
    await sent.promise;
    app.edit(reason, "novšie");
    delayed.resolve({ status, error });
    await retry;
    assert.equal(app.posts().length, 2);
    assert.deepEqual(app.posts()[1], app.posts()[0]);
    assert.ok(app.get("banner").textContent.includes(error));
    assert.deepEqual([app.field(reason).value, app.field("lg-ext-other").value], ["novšie", "ďalší"]);
    assert.equal(app.state.lastUnknown, null);
    await app.submit("legacy_exclude");
    assert.deepEqual(app.posts().at(-1).expected, { op: 5, ticket: 4, accounts: { fixture: 7 }, control: 7 });
    assert.notEqual(app.posts()[2].request_id, app.posts()[0].request_id);
  });
}

test("R2 X2: oneskorené odmietnutie neprekreslí novší pohľad", async () => {
  const sent = Promise.withResolvers(), delayed = Promise.withResolvers();
  const app = client(overview(1), page(10, [target]), new Error(), { status: 404 }, { status: 404 },
    () => { sent.resolve(); return delayed.promise; }, overview(7), page(30, [fresh]));
  await app.ctx.renderView();
  app.edit(reason, "staré");
  await app.submit("legacy_exclude");
  const retry = app.click("unknown-retry");
  await sent.promise;
  await app.ctx.renderView();
  app.edit(reason, "nové");
  const n = app.calls.length;
  delayed.resolve({ status: 422, error: "invalid_request" });
  await retry;
  assert.equal(app.calls.length, n);
  assert.equal(app.field(reason).value, "nové");
  assert.match(app.get("banner").textContent, /invalid_request/);
});

test("R2 X2: pri chybe obnovy ostane presný dôvod a vstupy len na čítanie", async () => {
  const app = client(overview(1), page(10, [target]), new Error(), { status: 404 }, { status: 404 },
    { status: 409, error: "external_conflict" }, overview(3), new Error());
  await app.ctx.renderView();
  app.edit(reason, "práca");
  await app.submit("legacy_exclude");
  await app.click("unknown-retry");
  assert.match(app.get("banner").textContent, /external_conflict/);
  assert.equal(app.field(reason).readOnly, true);
  assert.equal(app.field(reason).value, "práca");
  await app.field(reason).form.handlers.submit({ preventDefault() {} });
  assert.equal(app.posts().length, 2);
});

test("R2 X2: vybavený tiket a iné konto nedostanú úpravy ani pri ďalšom stránkovaní", async () => {
  const app = client(overview(1), page(10, [target, other]), new Error(), { status: 404 }, { status: 404 },
    { status: 422, error: "invalid_request" },
    { control: 7, accounts: [{ id: "fixture", version: 7 }, { id: "changed", version: 7 }] },
    page(20, [ticket("other", { legacy_status: "confirmed" })], "new"),
    page(20, [ticket("target", { account: "changed" })]));
  await app.ctx.renderView();
  app.edit(reason, "práca");
  app.edit("lg-ext-other", "ďalší");
  await app.submit("legacy_exclude");
  await app.click("unknown-retry");
  await app.more();
  assert.equal(app.field("lg-ext-other"), undefined);
  assert.equal(app.field(reason).value, "");
  assert.equal(app.posts().length, 2);
});

test("dvojklik pri stránkovaní nezduplikuje dáta ani neobnoví čakajúci vstup", async () => {
  const app = await waiting(page(20, [fresh]));
  await Promise.all([app.more(), app.more()]);
  assert.equal(app.state.ticketItems.length, 2);
  assert.equal(app.field(reason).value, "");
  assert.equal(app.calls.length, 6);
});

test("úspešný zápis zruší aj vstup čakajúci na inú stranu", async () => {
  const app = await waiting({ status: 200 }, page(30, [other], "after"), page(30, [fresh]));
  app.edit("lx-reason-other", "iné");
  await app.submit("legacy_exclude", "other");
  await app.more();
  assert.equal(app.posts()[1].data.ticket, "other");
  assert.equal(app.field(reason).value, "");
});

test("rozhodnutie rozpoznané v detaile zabráni obnove zo staršieho zoznamu", async () => {
  const app = client(overview(1), page(10, [target], "next"),
    page(20, [ticket("target", { legacy_status: "confirmed" })]), page(10, [other]));
  await app.ctx.renderView();
  app.edit(reason, "upravené");
  await app.ctx.showTicketDetail("target");
  await app.more();
  assert.equal(app.field(reason).value, "");
});

test("oneskorený prehľad po 409 neprepíše verzie z novšieho zobrazenia", async () => {
  const delayed = Promise.withResolvers(), requested = Promise.withResolvers();
  const app = client(overview(1), page(10, [target]), conflict,
    () => { requested.resolve(); return delayed.promise; }, overview(7), page(30, [fresh]));
  await app.ctx.renderView();
  app.edit(reason, "upravené");
  const pending = app.submit("legacy_exclude");
  await requested.promise;
  await app.ctx.renderView();
  delayed.resolve(overview(3));
  await pending;
  assert.equal(app.field(reason).value, "");
  assert.equal(app.state.versions.control, 7);
  assert.equal(app.state.versions.accounts.fixture, 7);
});

for (const replies of [[new Error()], [overview(3), new Error()]]) {
  test(`R1: po neúspešnej obnove ${replies.length === 1 ? "prehľadu" : "tiketov"} ostane vstup iba na čítanie`, async () => {
    const app = client(overview(1), page(10, [target]), conflict, ...replies, overview(7), page(30, [fresh]));
    await app.ctx.renderView();
    app.edit(reason, "upravené");
    await app.submit("legacy_exclude");
    assert.equal(app.field(reason)?.value, "upravené");
    assert.equal(app.field(reason).readOnly, true);
    const attempted = app.field(reason).form.handlers.submit({ preventDefault() {} });
    assert.equal(app.get("confirm-overlay").hidden, true);
    await attempted;
    assert.equal(app.posts().length, 1);
    assert.match(app.get("banner").textContent, /nepodarilo/);
    assert.match(app.get("banner").textContent, /nič sa nezapísalo/i);
    await app.ctx.renderView();
    assert.equal(app.field(reason).value, "");
    assert.equal(app.state.versions.control, 7);
  });
}

for (const [action, id] of Object.entries(actions)) {
  test(`${action}: ďalšia strana ponechá upravené pole správneho tiketu`, async () => {
    const app = client(overview(1), page(10, [target], "next"), page(10, [other]));
    await app.ctx.renderView();
    app.edit(id, "upravené");
    await app.more();
    assert.deepEqual(app.calls.at(-1).query, { limit: "50", cursor: "next", as_of_seq: "10" });
    assert.equal(app.field(id).value, "upravené");
    assert.equal(app.field(id.replace("target", "other")).value, "");
    assert.equal(app.posts().length, 0);
  });

  test(`${action}: po 409 počká na ďalšie strany a nové potvrdenie s čerstvými verziami`, async () => {
    const app = client(overview(1), page(10, [other], "old"), page(10, [target]), conflict,
      overview(3), page(20, [other], "new"), page(20, [ticket("middle")], "last"), page(20, [fresh]),
      { status: 200 }, page(30, [fresh]));
    await app.ctx.renderView();
    await app.more();
    app.edit(id, "upravené");
    const evidence = action === "legacy_confirm" ? "lg-ev-target" : "lx-ev-target";
    app.edit(evidence + "-type", "account_history");
    app.edit(evidence + "-ref", "syntetika");
    await app.submit(action);
    assert.match(app.get("banner").textContent, /Verzia sa medzitým zmenila/);
    assert.deepEqual(app.calls.map(c => c.path.split("/").at(-1)), ["overview", "tickets", "tickets", "command", "overview", "tickets"]);
    assert.deepEqual(app.calls.at(-1).query, { limit: "50" });
    assert.equal(app.field(id), undefined);
    assert.equal(app.field(id.replace("target", "other")).value, "");
    await app.more();
    assert.equal(app.field(id), undefined);
    await app.more();
    assert.deepEqual(app.calls.at(-1).query, { limit: "50", cursor: "last", as_of_seq: "20" });
    assert.equal(app.field(id).value, "upravené");
    assert.equal(app.field(id).dataset.edited, "1");
    assert.equal(app.field(evidence + "-type").value, "account_history");
    assert.equal(app.field(evidence + "-ref").value, "syntetika");
    assert.equal(app.posts().length, 1);
    app.edit(id, "skontrolované");
    await app.submit(action);
    const [first, second] = app.posts();
    assert.notEqual(first.request_id, second.request_id);
    assert.deepEqual(first.expected, { op: 2, ticket: 1, accounts: { fixture: 1 }, control: 1 });
    assert.deepEqual(second.expected, { op: 5, ticket: 4, accounts: { fixture: 3 }, control: 3 });
    assert.equal(second.action, action);
    assert.equal(second.data.ticket, "target");
    assert.equal(second.data.reason ?? second.data.accept.external_id, "skontrolované");
    assert.equal(app.field(id).value, "");
  });
}
