// node surebet/inspector/redesign/static/bettracker.test.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import {
  summary, balanceTotal, cumulativeSeries, byBook, bySport,
  weekSeries, monthSeries, calendarMonth, filterBets, settleProjection,
} from "./bettracker_stats.js";

const NOW = 1_700_000_000; // 14. 11. 2023 22:13 UTC
const leg = (book, stake, price, result) => ({
  book, bookmaker: book, stake_eur: stake, price,
  payout_eur: Math.round(stake * price * 100) / 100,
  result,
  actual_payout_eur: result === "won" ? Math.round(stake * price * 100) / 100 : result === "void" ? stake : 0,
  selection_name: "X", market_name: "M", event_name: "A – B",
});
const bet = (start, profit, legs, extra = {}) => ({
  id: extra.id || "bt_x", status: extra.status || "settled", result: extra.result || (profit > 0 ? "won" : profit < 0 ? "lost" : "even"),
  actual_profit_eur: profit, total_stake_eur: legs.reduce((s, l) => s + l.stake_eur, 0),
  legs, created_at: start - 3600,
  opportunity: { start, sport: extra.sport || "football", home: "A", away: "B", league: "Liga", market: "M" },
  source: extra.source,
});

// Scanner posiela začiatok zápasu v ISO, nie čas vytvorenia záznamu.
{
  const record = bet(NOW, 6, []);
  record.opportunity.start = "2023-11-14T23:13:20.000000+01:00";
  assert.equal(cumulativeSeries([record])[0][0], NOW * 1000);
}

// 1) súhrn: ROI = zisk / obrat vyhodnotených; pending sa nezapočítava
{
  const bets = [
    bet(NOW - 86400, 10, [leg("fortuna", 20, 2.1, "won"), leg("tipsport", 21, 2, "lost")]),
    bet(NOW - 40 * 86400, -5, [leg("fortuna", 10, 2, "lost"), leg("nike", 10, 2, "void")], { id: "bt_old" }),
    bet(NOW - 86400, 0, [leg("stake", 5, 2, null)], { status: "pending", result: null, id: "bt_p" }),
    { ...bet(NOW - 86400, 99, [leg("stake", 5, 2, "won")], { id: "bt_c" }), status: "cancelled" },
  ];
  const s = summary(bets, NOW);
  assert.equal(s.totalProfit, 5);
  assert.equal(s.turnover, 61);
  assert.ok(Math.abs(s.roi - (5 / 61) * 100) < 1e-9);
  assert.equal(s.profit30, 10);
  assert.equal(s.profit7, 10);
  assert.equal(s.pendingCount, 1);
  assert.equal(s.pendingStake, 5);
  assert.equal(balanceTotal({ fortuna: { balance_eur: 100, reserved_eur: 20, available_eur: 80 } }).available, 80);
}

// 2) kumulatívny vývoj podľa začiatku zápasu
{
  const bets = [
    bet(2000, 5, [leg("fortuna", 10, 2, "won"), leg("nike", 10, 2, "lost")], { id: "a" }),
    bet(1000, 3, [leg("fortuna", 10, 2, "won"), leg("nike", 10, 2, "lost")], { id: "b" }),
  ];
  assert.deepEqual(cumulativeSeries(bets), [[1000000, 3], [2000000, 8]]);
}

// 3) podľa stávkovky: profit nohy = výplata − vklad; void = 0
{
  const bets = [bet(NOW, 1, [leg("fortuna", 20, 2.1, "won"), leg("tipsport", 21, 2, "lost")])];
  const rows = byBook(bets);
  assert.equal(rows.find((r) => r.book === "fortuna").profit, 22);
  assert.equal(rows.find((r) => r.book === "tipsport").profit, -21);
  const srows = bySport(bets);
  assert.equal(srows[0].sport, "football");
  assert.equal(srows[0].profit, 1);
}

// 4) týždeň, mesiace, kalendár
{
  const bets = [bet(NOW, 7, [leg("fortuna", 10, 2, "won"), leg("nike", 10, 2, "lost")])];
  const wk = weekSeries(bets, 0, NOW);
  assert.equal(wk.bars.length, 7);
  assert.ok(wk.bars.some((b) => b.value === 7));
  assert.equal(monthSeries(bets, NOW).at(-1).value, 7);
  const cal = calendarMonth(bets, 2023, 10);
  assert.ok(cal.cells.some((c) => c && c.profit === 7));
  assert.equal(cal.total, 7);
}

// 5) filtre a vyhľadávanie
{
  const bets = [
    bet(NOW, 5, [leg("fortuna", 10, 2, "won")], { id: "bt_1" }),
    bet(NOW, -5, [leg("nike", 10, 2, "lost")], { id: "bt_2", result: "lost" }),
    bet(NOW, 0, [leg("stake", 10, 2, null)], { status: "pending", result: null, id: "bt_3" }),
  ];
  assert.equal(filterBets(bets, { filter: "all" }).length, 3);
  assert.equal(filterBets(bets, { filter: "pending" }).length, 1);
  assert.equal(filterBets(bets, { filter: "won" }).length, 1);
  assert.equal(filterBets(bets, { filter: "all", query: "bt_2" }).length, 1);
  assert.equal(filterBets(bets, { filter: "all", query: "fortuna" }).length, 1);
}

// 6) projekcia vyhodnotenia nikdy nepredvyplní výsledok – počíta z výberu
{
  const b = bet(NOW, 0, [leg("fortuna", 20, 2.1, null), leg("tipsport", 21, 2, null)], { status: "pending", result: null });
  b.legs.forEach((l) => { l.result = null; l.actual_payout_eur = null; });
  const p = settleProjection(b, ["won", "lost"]);
  assert.equal(p.profit, 1);
  assert.equal(p.result, "won");
  assert.equal(p.perBook.find((r) => r.book === "fortuna").delta, 22);
  const v = settleProjection(b, ["void", "void"]);
  assert.equal(v.result, "void");
  assert.equal(v.profit, 0);
}

// 7) UI DOM test: reconcile banner, #adj-review/#adj-diff prefill a adj-prefill handler prežijú renderView(true)
{
  const here = dirname(fileURLToPath(import.meta.url));
  const htmlPath = join(here, "../../static/bettracker.html");
  const jsPath = join(here, "../../static/bettracker.js");
  const htmlSrc = readFileSync(htmlPath, "utf8");
  const jsSrc = readFileSync(jsPath, "utf8");

  const decodeEntities = (s) => String(s)
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
  const VOID_TAGS = new Set(["input", "meta", "link", "br", "hr", "img"]);

  function createDom() {
    let activeEl = null;
    class FakeElement {
      constructor(tag) {
        this.tagName = tag.toUpperCase();
        this.attrs = {};
        this.children = [];
        this.parentNode = null;
        this._text = "";
        this._listeners = new Map();
        this.value = "";
        this.checked = false;
        this.disabled = false;
        this.hidden = false;
        this.open = false;
        this.dataset = new Proxy({}, {
          get: (_, prop) => {
            const attr = "data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
            return this.attrs[attr];
          },
          set: (_, prop, val) => {
            const attr = "data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
            this.attrs[attr] = String(val);
            return true;
          },
          deleteProperty: (_, prop) => {
            const attr = "data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
            delete this.attrs[attr];
            return true;
          },
        });
      }
      get id() { return this.attrs.id || ""; }
      set id(v) { this.attrs.id = String(v); }
      get className() { return this.attrs.class || ""; }
      set className(v) { this.attrs.class = String(v); }
      get type() { return this.attrs.type || ""; }
      get name() { return this.attrs.name || ""; }
      get textContent() {
        if (!this.children.length) return this._text;
        return this._text + this.children.map((c) => c.textContent).join("");
      }
      set textContent(v) { this.children = []; this._text = String(v ?? ""); }
      get innerHTML() { return this._rawHtml || ""; }
      set innerHTML(html) {
        this._rawHtml = String(html ?? "");
        this.children = [];
        this._text = "";
        parseInto(this, this._rawHtml);
      }
      setAttribute(k, v) {
        this.attrs[k] = String(v);
        if (k === "value") this.value = String(v);
        if (k === "hidden") this.hidden = true;
        if (k === "disabled") this.disabled = true;
        if (k === "checked") this.checked = true;
        if (k === "open") this.open = true;
      }
      removeAttribute(k) {
        delete this.attrs[k];
        if (k === "hidden") this.hidden = false;
        if (k === "disabled") this.disabled = false;
        if (k === "checked") this.checked = false;
        if (k === "open") this.open = false;
      }
      appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
      addEventListener(type, fn, opts) {
        const cap = opts === true || (opts && opts.capture);
        const key = (cap ? "capture:" : "") + type;
        if (!this._listeners.has(key)) this._listeners.set(key, []);
        this._listeners.get(key).push(fn);
      }
      dispatchEvent(ev) {
        ev.target = ev.target || this;
        const chain = [];
        let cur = this;
        while (cur) { chain.push(cur); cur = cur.parentNode; }
        for (let i = chain.length - 1; i >= 0; i--) {
          for (const fn of (chain[i]._listeners.get("capture:" + ev.type) || [])) {
            fn.call(chain[i], ev);
            if (ev._stopped) return !ev.defaultPrevented;
          }
        }
        for (let i = 0; i < chain.length; i++) {
          for (const fn of (chain[i]._listeners.get(ev.type) || [])) {
            fn.call(chain[i], ev);
            if (ev._stopped) return !ev.defaultPrevented;
          }
        }
        return !ev.defaultPrevented;
      }
      click() {
        const ev = { type: "click", target: this, preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this._stopped = true; } };
        this.dispatchEvent(ev);
      }
      focus() { activeEl = this; }
      scrollIntoView() {}
      matches(sel) { return matchesSelector(this, sel); }
      closest(sel) {
        let cur = this;
        while (cur) { if (matchesSelector(cur, sel)) return cur; cur = cur.parentNode; }
        return null;
      }
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
      querySelectorAll(sel) {
        const out = [];
        const walk = (node) => {
          for (const ch of node.children) {
            if (matchesSelector(ch, sel)) out.push(ch);
            walk(ch);
          }
        };
        walk(this);
        return out;
      }
    }

    function matchesSimple(el, sel) {
      let s = sel.trim();
      if (!s) return false;
      const tagM = /^([a-zA-Z0-9-]+)/.exec(s);
      if (tagM) {
        if (el.tagName !== tagM[1].toUpperCase()) return false;
        s = s.slice(tagM[1].length);
      }
      while (s.length) {
        if (s[0] === "#") {
          const m = /^#([a-zA-Z0-9_-]+)/.exec(s);
          if (!m || el.id !== m[1]) return false;
          s = s.slice(m[0].length);
        } else if (s[0] === ".") {
          const m = /^\.([a-zA-Z0-9_-]+)/.exec(s);
          if (!m || !el.className.split(/\s+/).includes(m[1])) return false;
          s = s.slice(m[0].length);
        } else if (s[0] === "[") {
          const m = /^\[([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/.exec(s);
          if (!m) return false;
          const attr = m[1];
          const val = m[2] ?? m[3] ?? m[4];
          if (!(attr in el.attrs)) {
            if (attr === "hidden" && el.hidden) { /* ok */ }
            else return false;
          }
          if (val !== undefined && el.attrs[attr] !== val) return false;
          s = s.slice(m[0].length);
        } else {
          return false;
        }
      }
      return true;
    }

    function matchesSelector(el, selector) {
      return selector.split(",").some((part) => {
        const tokens = part.trim().split(/\s+/).filter(Boolean);
        if (!tokens.length || !matchesSimple(el, tokens[tokens.length - 1])) return false;
        let cur = el.parentNode;
        for (let i = tokens.length - 2; i >= 0; i--) {
          while (cur && !matchesSimple(cur, tokens[i])) cur = cur.parentNode;
          if (!cur) return false;
          cur = cur.parentNode;
        }
        return true;
      });
    }

    function parseInto(root, html) {
      const stack = [root];
      const tagRe = /<!--[\s\S]*?-->|<(\/?)([a-zA-Z0-9-]+)([^>]*)>/g;
      let last = 0;
      let m;
      while ((m = tagRe.exec(html))) {
        if (m.index > last) {
          const txt = decodeEntities(html.slice(last, m.index));
          if (stack[stack.length - 1] === root) root._text += txt;
          else stack[stack.length - 1]._text += txt;
        }
        last = tagRe.lastIndex;
        if (m[0].startsWith("<!--")) continue;
        const closing = m[1] === "/";
        const tag = m[2].toLowerCase();
        const attrStr = m[3] || "";
        if (closing) {
          for (let i = stack.length - 1; i >= 1; i--) {
            if (stack[i].tagName === tag.toUpperCase()) { stack.length = i; break; }
          }
          continue;
        }
        const el = new FakeElement(tag);
        const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
        let am;
        while ((am = attrRe.exec(attrStr))) {
          const k = am[1];
          const v = am[2] ?? am[3] ?? am[4] ?? "";
          el.setAttribute(k, decodeEntities(v));
        }
        stack[stack.length - 1].appendChild(el);
        if (!VOID_TAGS.has(tag) && !attrStr.trim().endsWith("/")) stack.push(el);
      }
      if (last < html.length) stack[stack.length - 1]._text += decodeEntities(html.slice(last));
    }

    const body = new FakeElement("body");
    const bodyMatch = /<body>([\s\S]*)<\/body>/i.exec(htmlSrc);
    body.innerHTML = bodyMatch ? bodyMatch[1] : htmlSrc;
    const document = {
      body,
      hidden: false,
      get activeElement() { return activeEl; },
      addEventListener(type, fn, opts) { body.addEventListener(type, fn, opts); },
      getElementById(id) { return body.querySelector(`[id="${id}"]`); },
      querySelector(sel) { return body.querySelector(sel); },
      querySelectorAll(sel) { return body.querySelectorAll(sel); },
    };
    return { document, getActiveElement: () => activeEl };
  }

  const { document, getActiveElement } = createDom();
  const acctId = "11111111-1111-4111-8111-111111111111";
  const revId = "22222222-2222-4222-8222-222222222222";
  const nowUs = 1_797_354_000_000_000;
  let acctVersion = 1;
  let controlVer = 0;

  const fetchCalls = [];
  const fakeFetch = async (url, opts = {}) => {
    fetchCalls.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
    if (url.startsWith("/api/bettracker/v2/overview")) {
      return {
        ok: true, status: 200,
        async json() {
          return {
            as_of_us: nowUs, control: controlVer, stopped: false, restore_pending: false,
            backup_verified: true, last_seq: 3, totals_by_currency: [], alerts: [],
            accounts: [{
              id: acctId, book: "fortuna", alias: "A", currency: "EUR", scale: 2,
              version: acctVersion, status: "active",
              rules: { cash_floor: 0, reserve_buffer: 0, op_bankroll_bp: 10000, step: 1, stake_min: 100, stake_max: 50000, max_balance_age_s: 3600, payout_verified: true },
              rev: 1, reconciled_us: nowUs, cash: 10000, held: 0, held_by_kind: {},
              turnover_day: 0, turnover_week: 0, open_cost: 0, available: 10000,
              limits: [], max_minor: 50000, eligible: true, reasons: [], health: {},
            }],
          };
        },
      };
    }
    if (url.startsWith("/api/bettracker/v2/daily")) {
      return { ok: true, status: 200, async json() { return { date: "2026-12-15", placed_vs_limit: {}, totals_by_currency: [], accounts: [] }; } };
    }
    if (url.startsWith("/api/bettracker/v2/command")) {
      const payload = JSON.parse(opts.body);
      acctVersion += 1;
      if (payload.action === "reconcile") {
        return {
          ok: true, status: 200,
          async json() {
            return {
              request_id: payload.request_id,
              versions: { control: controlVer, accounts: { [acctId]: acctVersion } },
              detail: { review: revId, book_minor: 10000, difference_minor: -250 },
            };
          },
        };
      }
      if (payload.action === "adjust") {
        return {
          ok: true, status: 200,
          async json() {
            return {
              request_id: payload.request_id,
              versions: { control: controlVer, accounts: { [acctId]: acctVersion } },
              detail: { adjusted: true },
            };
          },
        };
      }
    }
    throw new Error("Unexpected fetch: " + url);
  };

  const timers = [];
  const ctx = {
    document,
    window: { addEventListener() {} },
    location: { hash: "", pathname: "/operator/bettracker/", search: "" },
    history: { replaceState() {} },
    CSS: { escape: (s) => String(s) },
    URLSearchParams,
    Intl,
    AbortController,
    crypto: globalThis.crypto,
    fetch: fakeFetch,
    setTimeout: (fn, ms) => { const h = { fn, ms }; timers.push(h); return h; },
    clearTimeout: () => {},
    setInterval: () => ({}),
    clearInterval: () => {},
    console,
    Date, Math, Number, String, Boolean, Array, Object, Map, Set, BigInt, JSON, RegExp, Error, Promise,
  };
  vm.runInNewContext(jsSrc, ctx);

  // Odomknúť UI a prepnúť na pohľad „Kontá a pravidlá“
  const flush = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r)); };
  document.getElementById("key-input").value = "a".repeat(64);
  document.getElementById("unlock-form").dispatchEvent({
    type: "submit", preventDefault() {}, stopPropagation() {},
  });
  await flush();

  document.querySelector('#mainnav [data-view="accounts"]').click();
  await flush();

  // Vyplniť a odoslať reconcile s rozdielom -2.50 EUR (97,50 vs 100,00)
  document.getElementById("rec-stmt-" + acctId).value = "97.50";
  document.getElementById("rec-at-" + acctId).value = "2026-12-15T12:00:00";
  document.getElementById("rec-reason-" + acctId).value = "výpis nesedí";
  document.getElementById("rec-ev-" + acctId + "-ref").value = "stmt-1";
  document.getElementById("rec-ev-" + acctId + "-at").value = "2026-12-15T12:00:00";

  const recForm = document.querySelector(`form[data-form="reconcile"][data-account="${acctId}"]`);
  recForm.dispatchEvent({ type: "submit", preventDefault() {}, stopPropagation() {} });
  await flush();
  // Potvrdiť dialóg
  const chk = document.getElementById("confirm-check");
  chk.checked = true;
  chk.dispatchEvent({ type: "change" });
  document.getElementById("confirm-ok").click();
  await flush();

  // Overiť, že po renderView(true) zostal inline banner, prefill hodnoty aj klikateľný adj-prefill
  const slot = document.querySelector(`[data-reconcile-slot="${acctId}"]`);
  assert.ok(slot, "chýba data-reconcile-slot");
  const warnBanner = slot.querySelector(".banner.warn");
  assert.ok(warnBanner, "reconcile mismatch banner zmizol po renderView(true)");
  assert.ok(warnBanner.textContent.includes(revId), "banner neobsahuje review ID");

  const adjRev = document.getElementById("adj-review-" + acctId);
  const adjDiff = document.getElementById("adj-diff-" + acctId);
  assert.equal(adjRev.value, revId, "#adj-review neostal predvyplnený po renderView(true)");
  assert.equal(adjDiff.value, "-2.5", "#adj-diff neostal predvyplnený po renderView(true)");

  const prefillBtn = slot.querySelector('[data-action="adj-prefill"]');
  assert.ok(prefillBtn, "tlačidlo adj-prefill zmizlo po renderView(true)");
  adjRev.value = "";
  adjDiff.value = "";
  const det = adjRev.closest("details");
  if (det) det.open = false;
  prefillBtn.click();
  assert.equal(adjRev.value, revId, "adj-prefill click handler nevyplnil #adj-review");
  assert.equal(adjDiff.value, "-2.5", "adj-prefill click handler nevyplnil #adj-diff");
  assert.equal(det.open, true, "adj-prefill click handler neotvoril <details>");
  assert.equal(getActiveElement(), adjRev, "adj-prefill click handler nezaostril #adj-review");

  // Zaúčtovanie adjust odstráni starý reconcile banner pri nasledujúcom renderView(true)
  document.getElementById("adj-reason-" + acctId).value = "bankový poplatok";
  document.getElementById("adj-ev-" + acctId + "-ref").value = "adj-1";
  document.getElementById("adj-ev-" + acctId + "-at").value = "2026-12-15T12:01:00";
  const adjForm = document.querySelector(`form[data-form="adjust"][data-account="${acctId}"]`);
  adjForm.dispatchEvent({ type: "submit", preventDefault() {}, stopPropagation() {} });
  await flush();
  chk.checked = true;
  chk.dispatchEvent({ type: "change" });
  document.getElementById("confirm-ok").click();
  await flush();
  assert.equal(document.querySelector(`[data-reconcile-slot="${acctId}"] .banner`), null);
}

console.log("bettracker stats + dom: OK");
