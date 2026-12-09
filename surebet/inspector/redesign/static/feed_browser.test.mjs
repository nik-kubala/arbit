// Node test čistej pager logiky (bez DOM/siete). Spustenie:
//   node surebet/inspector/redesign/static/feed_browser.test.mjs
import assert from "node:assert/strict";
import { buildFeedQuery, mergeEntries, createFeedPager, FEED_BOOKS, FEED_PAGE_SIZE } from "./feed_browser.js";

const ent = (q, k = "price_up", extra = {}) => ({ q, t: 1700000000 + q, k, b: "FortunaSK", s: "prematch", ...extra });

// 1) query: len povolené kľúče, limit orezaný na 1..200, before len kladné celé číslo
const qs = (s) => new URLSearchParams(s.slice(s.indexOf("?") + 1));
{
  const q = qs(buildFeedQuery({ bk: "NikeSK", limit: 9999, before: 42, src: "prematch", sp: "football", fid: "a 1", kinds: ["price_up", "bogus"], live: false }));
  assert.deepEqual([...q.keys()].sort(), ["before", "bk", "fid", "kinds", "limit", "live", "sp", "src"]);
  assert.equal(q.get("bk"), "NikeSK");
  assert.equal(q.get("limit"), String(FEED_PAGE_SIZE));
  assert.equal(q.get("before"), "42");
  assert.equal(q.get("kinds"), "price_up");
  assert.equal(q.get("live"), "0");
  assert.equal(qs(buildFeedQuery({ bk: "Stake", live: true })).get("live"), "1");
  assert.equal(qs(buildFeedQuery({ bk: "Stake" })).has("before"), false);
  assert.equal(qs(buildFeedQuery({ bk: "Stake", before: 0 })).has("before"), false);
  assert.equal(qs(buildFeedQuery({ bk: "Stake", before: 1.5 })).has("before"), false);
  assert.equal(qs(buildFeedQuery({ bk: "Stake", limit: 0 })).get("limit"), "1");
  assert.ok(FEED_BOOKS.includes("FortunaSK") && FEED_BOOKS.length === 6);
}

// 2) merge: dedup podľa q, zostupné poradie, neplatné q vypadnú
{
  const m = mergeEntries([ent(3), ent(1)], [ent(2), ent(3), { q: 0, k: "x" }, null, ent(4)]);
  assert.deepEqual(m.map((e) => e.q), [4, 3, 2, 1]);
}

// 3) paginácia: prvá strana bez before, staršie strany s before = najstaršie načítané q
{
  const pages = {
    first: { epoch: "e1", seq: 5, entries: [ent(5), ent(4), ent(3)] },
    older1: { epoch: "e1", seq: 5, entries: [ent(2), ent(1)] },
    empty: { epoch: "e1", seq: 5, entries: [] },
  };
  const calls = [];
  const fetchPage = async (p) => {
    calls.push(p);
    if (p.includes("before=3")) return pages.older1;
    if (p.includes("before=1")) return pages.empty;
    return pages.first;
  };
  const pager = createFeedPager(fetchPage, { limit: 3 });
  let st = await pager.loadFirst({ bk: "FortunaSK" });
  assert.deepEqual(st.entries.map((e) => e.q), [5, 4, 3]);
  assert.equal(st.cursor, 3); assert.equal(st.done, false);
  assert.ok(!calls[0].includes("before="));
  st = await pager.loadOlder();
  assert.deepEqual(st.entries.map((e) => e.q), [5, 4, 3, 2, 1]);
  assert.ok(calls[1].includes("before=3"));
  st = await pager.loadOlder();
  assert.equal(st.done, true);
  assert.deepEqual(st.entries.map((e) => e.q), [5, 4, 3, 2, 1]);
  const n = calls.length;
  st = await pager.loadOlder(); // done: žiadny ďalší fetch
  assert.equal(calls.length, n);
}

// 4) zmena filtrov zahodí pomalú starú odpoveď (gen guard)
{
  let release;
  const slow = new Promise((r) => { release = r; });
  const fetchPage = async (p) => {
    if (p.includes("bk=FortunaSK")) { await slow; return { epoch: "e1", seq: 9, entries: [ent(9)] }; }
    return { epoch: "e1", seq: 1, entries: [ent(1)] };
  };
  const pager = createFeedPager(fetchPage, { limit: 10 });
  const p1 = pager.loadFirst({ bk: "FortunaSK" });
  const st2 = await pager.loadFirst({ bk: "NikeSK" });
  release();
  await p1;
  const st = pager.state;
  assert.equal(st.filters.bk, "NikeSK");
  assert.deepEqual(st.entries.map((e) => e.q), [1]);
  assert.deepEqual(st2.entries.map((e) => e.q), [1]);
}

// 5) zmena epochy pri staršej strane: zahodiť strany a reload od najnovšej (raz)
{
  let calls = 0;
  const fetchPage = async (p) => {
    calls++;
    if (p.includes("before=")) return { epoch: "e2", seq: 100, entries: [ent(100)] };
    return calls <= 1
      ? { epoch: "e1", seq: 5, entries: [ent(5), ent(4)] }
      : { epoch: "e2", seq: 100, entries: [ent(100), ent(99)] };
  };
  const pager = createFeedPager(fetchPage, { limit: 2 });
  let st = await pager.loadFirst({ bk: "Tipos" });
  assert.equal(st.epoch, "e1");
  st = await pager.loadOlder();
  assert.equal(st.epoch, "e2");
  assert.deepEqual(st.entries.map((e) => e.q), [100, 99]);
}

// 6) chyba pri prvej strane: explicitný error, prázdny zoznam; chyba pri starších: záznamy zostávajú
{
  const boom = Object.assign(new Error("down"), { status: 503 });
  const pager1 = createFeedPager(async () => { throw boom; });
  const st1 = await pager1.loadFirst({ bk: "Stake" });
  assert.equal(st1.error, boom);
  assert.equal(st1.entries.length, 0);

  let failOlder = true;
  const fetchPage = async (p) => {
    if (p.includes("before=") && failOlder) throw boom;
    if (p.includes("before=")) return { epoch: "e1", seq: 3, entries: [ent(1)] };
    return { epoch: "e1", seq: 3, entries: [ent(3), ent(2)] };
  };
  const pager2 = createFeedPager(fetchPage, { limit: 2 });
  let st = await pager2.loadFirst({ bk: "Stake" });
  st = await pager2.loadOlder();
  assert.equal(st.error, boom);
  assert.deepEqual(st.entries.map((e) => e.q), [3, 2]);
  failOlder = false;
  st = await pager2.loadOlder(); // retry s rovnakým kurzorom
  assert.equal(st.error, null);
  assert.deepEqual(st.entries.map((e) => e.q), [3, 2, 1]);
}

// 7) prázdna prvá strana (epoch null = žiadna história) vs. filtrovaný koniec
{
  const pager = createFeedPager(async () => ({ epoch: null, seq: 0, entries: [] }));
  const st = await pager.loadFirst({ bk: "TipsportSK" });
  assert.equal(st.entries.length, 0);
  assert.equal(st.epoch, null);
  assert.equal(st.done, true);
}

console.log("feed_browser.test.mjs OK");
