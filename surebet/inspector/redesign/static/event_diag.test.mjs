// Offline testy event_diag.js (bez DOM, bez siete).
// Spustenie: node surebet/inspector/redesign/static/event_diag.test.mjs
// Čisté funkcie + loadEventDiagnostic s injektovaným fake `get`.
import assert from "node:assert/strict";
import {
  eventPath, resolutionPath, diagPath, rawPath, feedPath, isUnknownEvent,
  sanitizeExtra, nativeProjection, eventSummary, resolutionSummary,
  diagSummary, loadEventDiagnostic, rawAllowed, normalizeQuery, marketMatches,
  MK_FILTERS, filterMarkets, marketCounts, semanticsText, mergeOlderHistory,
  loadOlderHistory, loadRawEvent, validateRawIdentity,
} from "./event_diag.js";

const NOW = 1_700_000_000;

// cesty: bk/src/fid escapované, resolution bez src
assert.equal(eventPath("Fortuna SK", "pre/match", "a b&c"),
  "/api/event?bk=Fortuna%20SK&src=pre%2Fmatch&fid=a%20b%26c");
assert.equal(resolutionPath("NikeSK", "x/1"), "/api/resolution?bk=NikeSK&fid=x%2F1");
assert.equal(diagPath("Tipos"), "/api/diag?bk=Tipos");

// 404 => unknown_event (ApiError tvar z core.js)
assert.equal(isUnknownEvent({ status: 404 }), true);
assert.equal(isUnknownEvent({ status: 500 }), false);
assert.equal(isUnknownEvent(null), false);

// sanitizeExtra: URL/token/session polia von, bežné polia zostanú
{
  const { safe, dropped } = sanitizeExtra({
    table_id: "t-1", event_url: "https://example.com/x", url: "/live/1",
    jsessionid: "abc", "Set-Cookie": "x=1", auth_token: "tok", note: "<script>alert(1)</script>",
    nested: { Authorization: "Bearer xx", ok: 1 }, list: [{ href: "https://e" }, 2],
  });
  assert.equal(safe.table_id, "t-1");
  assert.equal(safe.event_url, undefined);
  assert.equal(safe.url, undefined);
  assert.equal(safe.jsessionid, undefined);
  assert.equal(safe["Set-Cookie"], undefined);
  assert.equal(safe.auth_token, undefined);
  assert.equal(safe.nested.Authorization, undefined);
  assert.equal(safe.nested.ok, 1);
  assert.equal(safe.list[1], 2);
  assert.ok(dropped.length >= 5, dropped.join(","));
  assert.ok(!String(safe.list[0].href).includes("://")); // URL hodnota je nahradená placeholderom
  assert.equal(typeof safe.note, "string"); // text zostáva textom (h() ho escapuje)
}
assert.deepEqual(sanitizeExtra(null), { safe: {}, dropped: [] });

// nativeProjection: link z payloadu sa nikdy nevykreslí
{
  const p = nativeProjection({
    extra: { competition_id: 7, url: "https://bookmaker.example/live" },
    link: { url: "https://bookmaker.example/live", kind: "source" },
    markets: [{ id: "m1", name: "1X2", type_id: "t1", status: "open",
      extra: { table_id: "t1", cookie: "nope" },
      selections: [{ id: "s1", name: "A", role: "home", status: "open", extra: { opp_number: "1" } }] }],
  });
  const text = JSON.stringify(p);
  assert.ok(!text.includes("bookmaker.example"), text);
  assert.equal(p.fixture.competition_id, 7);
  assert.equal(p.markets[0].extra.table_id, "t1");
  assert.equal(p.markets[0].selections[0].extra.opp_number, "1");
  assert.equal(nativeProjection(null), null);
}

// eventSummary: banner stavy + stale trh + history riadky bez HTML interpretácie
{
  const ev = eventSummary({
    now: NOW, bookmaker: "FortunaSK", source: "prematch", id: "42",
    sport: "football", sport_raw: "Football", competition: "Liga", competition_id: "c1",
    start: NOW + 3600, live: false, status: "open", complete: true, declared_markets: 3,
    confirmed_at: NOW - 10, max_age: 120, source_ts: null, received_at: NOW - 5,
    removed_at: null, removed_why: null, source_state: { usable: false, state: "degraded", reasons: ["x"] },
    fixture_rejection: null, also_in: ["live"],
    link: { url: "https://should-not-appear.example/", kind: "source" },
    markets: [{ id: "m1", name: "<b>1X2</b>", type_id: "t", status: "open", key: null, why: "unclassified",
      expires: NOW - 1, selections: [{ id: "s1", name: "A</td><script>", role: "home", price: 2.1, status: "open", offered: true, move: null }] }],
    gone: [{ id: "g1" }], history: [{ q: 1, t: NOW, k: "price_up", e: "A – B", mn: "1X2", sn: "A", o: 2.0, n: 2.1, x: "" }],
  });
  assert.ok(ev.banners.some((b) => b.kind === "bad" && b.text.includes("nepoužiteľný")));
  assert.equal(ev.markets[0].stale, true);
  assert.equal(ev.markets[0].name, "<b>1X2</b>"); // zostáva čistý text, escapuje až DOM vrstva
  assert.equal(ev.goneCount, 1);
  assert.deepEqual(ev.history[0], { q: 1, t: NOW, k: "price_up", event: "A – B", live: false, market: "1X2", selection: "A", from: 2.0, to: 2.1, note: "" });
  assert.equal(eventSummary(null), null);
}

// resolutionSummary + diagSummary znášajú chýbajúce polia
{
  const r = resolutionSummary({
    now: NOW, header: "prematch", reason: null, detail: null, fixture_rejection: null,
    carriers: [{ stream: "prematch", available: true, priority: 1, live: false, confirmed_at: NOW - 3, complete: true, markets: 2, name: "A – B", sport: "football", start: NOW + 60, why: [] }],
    markets: [{ id: "m1", name: "1X2", status: "open", key: "h2h", why: null, detail: null, stream: "prematch", copies: ["prematch"], confirmed_at: NOW - 3,
      selections: [{ id: "s1", name: "A", role: "home", price: 1.9, status: "open", offered: true }] }],
    excluded_markets: [{ id: "m2", reason: "stale", stream: "prematch", detail: null }],
  });
  assert.equal(r.carriers[0].stream, "prematch");
  assert.equal(r.markets[0].key, "h2h");
  assert.equal(r.excluded[0].reason, "stale");
  assert.equal(resolutionSummary(null), null);

  const d = diagSummary({ now: NOW, sources: [{ source: "prematch", usable: true, state: "ok", reasons: [], epoch: "e1", seq: 5,
    collected: { fixtures: 10, live: 1, markets: 20, selections: 40, offered: 38 }, classified_markets: 18,
    markets: { stale: 0, suspended: 1, closed: 2, unclassified: 2, removed_recent: 1 }, duplicate_fixture_count: 0, problems: [], transport: { snapshots: 3 } }],
    reports: { prematch: { fixtures: 10, events: 9, markets: 20, markets_exported: 18, quotes: 36, fixture_rejections: {}, market_rejections: {} }, live: null },
    transport: [], resources: null });
  assert.equal(d.sources[0].fixtures, 10);
  assert.equal(d.reports.live, null); // chýbajúca správa => null, nie pád
  assert.equal(diagSummary(null), null);
  assert.deepEqual(diagSummary({}).sources, []);
}

// loadEventDiagnostic: 404 = unknown (nie chyba), iné chyby prechádzajú, časti sú nezávislé
{
  const err404 = Object.assign(new Error("/api/event: 404"), { status: 404 });
  const loaded = await loadEventDiagnostic({
    bookmaker: "FortunaSK", source: "prematch", fixtureId: "gone",
    get: async (p) => { if (p.startsWith("/api/event")) throw err404; if (p.startsWith("/api/resolution")) throw err404; return { sources: [] }; },
  });
  assert.equal(loaded.event, null);
  assert.equal(loaded.eventUnknown, true);
  assert.equal(loaded.resolutionUnknown, true);
  assert.deepEqual(loaded.diag, { sources: [] }); // diag stále funguje

  const ok = await loadEventDiagnostic({
    bookmaker: "Tipos", source: "prematch", fixtureId: "7",
    get: async (p) => {
      if (p.startsWith("/api/event")) return { id: "7" };
      if (p.startsWith("/api/resolution")) throw Object.assign(new Error("boom"), { status: 502 });
      return { sources: [] };
    },
  });
  assert.deepEqual(ok.event, { id: "7" });
  assert.equal(ok.resolution, null);
  assert.equal(ok.resolutionUnknown, false);
  assert.equal(ok.resolutionError.status, 502);
}

// raw/feed cesty: presné bk/src/fid escapované
assert.equal(rawPath("NikeSK", "live", "a/b"), "/api/raw?bk=NikeSK&src=live&fid=a%2Fb");
assert.equal(feedPath("FortunaSK", "prematch", "42", 99), "/api/feed?bk=FortunaSK&fid=42&src=prematch&before=99&limit=200");

// rawAllowed: len operator===true + same-origin http(s) + neprázdne presné trio
assert.equal(rawAllowed({ operator: true, metaOperator: true, inspectorOrigin: "https://panel.example", bookmaker: "FortunaSK", source: "prematch", fixtureId: "42" },
  { protocol: "https:", origin: "https://panel.example" }), true);
assert.equal(rawAllowed({ operator: true, inspectorOrigin: "https://evil.example", bookmaker: "FortunaSK", source: "prematch", fixtureId: "42" },
  { protocol: "https:", origin: "https://panel.example" }), false);
assert.equal(rawAllowed({ operator: "true", inspectorOrigin: "https://panel.example", bookmaker: "FortunaSK", source: "prematch", fixtureId: "42" },
  { protocol: "https:", origin: "https://panel.example" }), false);
assert.equal(rawAllowed({ operator: true, inspectorOrigin: "https://panel.example", bookmaker: "FortunaSK", source: "prematch", fixtureId: "  " },
  { protocol: "https:", origin: "https://panel.example" }), false);
assert.equal(rawAllowed({ operator: true, inspectorOrigin: "https://panel.example", bookmaker: "FortunaSK", source: "prematch", fixtureId: "42" },
  { protocol: "javascript:", origin: "null" }), false);

// loadRawEvent: explicitne, GET presnej cesty, text (žiadne linky), cudzí origin odmietnutý pred fetchom
{
  const calls = [];
  const got = await loadRawEvent({ bookmaker: "NikeSK", source: "live", fixtureId: "7", operator: true, metaOperator: true,
    inspectorOrigin: "https://panel.example", locationLike: { protocol: "https:", origin: "https://panel.example" },
    get: async (p) => { calls.push(p); return { id: "7", link: { url: "https://x.example/" } }; } });
  assert.deepEqual(calls, ["/api/raw?bk=NikeSK&src=live&fid=7"]);
  assert.equal(got.id, "7");
  await assert.rejects(loadRawEvent({ bookmaker: "NikeSK", source: "live", fixtureId: "7", operator: false,
    inspectorOrigin: "https://panel.example", locationLike: { protocol: "https:", origin: "https://panel.example" },
    get: async () => { throw new Error("must not fetch"); } }), /operátor|same-origin/i);
}
// Main priority: production UI navyše vyžaduje server meta surebet-operator=enabled;
// hub.raw identity sa validuje, keď je prítomná (asdict fx nesie bookmaker/source/id).
assert.equal(rawAllowed({ operator: true, metaOperator: true, inspectorOrigin: "https://panel.example", bookmaker: "FortunaSK", source: "prematch", fixtureId: "42" },
  { protocol: "https:", origin: "https://panel.example" }), true);
assert.equal(rawAllowed({ operator: true, metaOperator: false, inspectorOrigin: "https://panel.example", bookmaker: "FortunaSK", source: "prematch", fixtureId: "42" },
  { protocol: "https:", origin: "https://panel.example" }), false);
assert.deepEqual(validateRawIdentity({ bookmaker: "FortunaSK", source: "prematch", id: "42" }, "FortunaSK", "prematch", "42"), { ok: true });
assert.equal(validateRawIdentity({ bookmaker: "Tipos", source: "prematch", id: "42" }, "FortunaSK", "prematch", "42").ok, false);
assert.equal(validateRawIdentity({ id: "999" }, "FortunaSK", "prematch", "42").ok, false);
assert.deepEqual(validateRawIdentity({ extra: { x: 1 } }, "FortunaSK", "prematch", "42"), { ok: true }); // chýbajúca identita = nevalidovať
{
  await assert.rejects(loadRawEvent({ bookmaker: "NikeSK", source: "live", fixtureId: "7", operator: true, metaOperator: true,
    inspectorOrigin: "https://panel.example", locationLike: { protocol: "https:", origin: "https://panel.example" },
    get: async () => ({ bookmaker: "Stake", source: "live", id: "7" }) }), /identit/i);
}

// classic MK_FILTERS + search name/type/ID/selection + filter + counts (vrátane gone)
assert.deepEqual(MK_FILTERS.map(([v]) => v), ["all", "arb", "out", "lock", "new", "gone"]);
assert.equal(normalizeQuery("  ŽLUTÝ  Kôň "), "zluty kon");
{
  const markets = [
    { id: "m1", name: "1X2", type_id: "h2h", status: "open", key: "h2h", new_at: NOW - 10, selections: [{ id: "s1", name: "Slavia Praha" }] },
    { id: "m2", name: "Počet gólov", type_id: "totals25", status: "suspended", key: null, selections: [{ id: "sel-unique", name: "Viac 2,5" }] },
    { id: "m3", name: "Postup", type_id: "t3", status: "open", key: null, new_at: NOW - 99999, selections: [{ id: "s3", name: "Domáci" }] },
  ];
  const gone = [{ id: "g1", name: "1X2 starý", type_id: "h2h", selections: [{ id: "gs1", name: "Slavia" }] }];
  assert.equal(marketMatches(markets[0], "slavia"), true);
  assert.equal(marketMatches(markets[0], "H2H"), true);
  assert.equal(marketMatches(markets[0], "m1"), true);
  assert.equal(marketMatches(markets[1], "totals25"), true);
  assert.equal(marketMatches(markets[1], "sel-unique"), true); // ID výberu sa hľadá, distinct od type_id substringu
  assert.equal(marketMatches(markets[1], "unique"), true);
  assert.equal(marketMatches(markets[2], "postup"), true);
  assert.equal(marketMatches(markets[2], "zzz"), false);
  assert.deepEqual(marketCounts(markets, gone, NOW, 300), { all: 3, arb: 1, out: 2, lock: 1, new: 1, gone: 1 });
  assert.deepEqual(filterMarkets(markets, gone, { q: "", f: "arb", now: NOW, newSec: 300 }).map((m) => m.id), ["m1"]);
  assert.deepEqual(filterMarkets(markets, gone, { q: "", f: "out", now: NOW, newSec: 300 }).map((m) => m.id), ["m2", "m3"]);
  assert.deepEqual(filterMarkets(markets, gone, { q: "", f: "lock", now: NOW, newSec: 300 }).map((m) => m.id), ["m2"]);
  assert.deepEqual(filterMarkets(markets, gone, { q: "", f: "new", now: NOW, newSec: 300 }).map((m) => m.id), ["m1"]);
  assert.deepEqual(filterMarkets(markets, gone, { q: "slavia", f: "all", now: NOW, newSec: 300 }).map((m) => m.id), ["m1", "g1"]);
  assert.deepEqual(filterMarkets(markets, gone, { q: "slavia", f: "gone", now: NOW, newSec: 300 }).map((m) => m.id), ["g1"]);
  assert.deepEqual(filterMarkets(markets, gone, { q: "slavia", f: "arb", now: NOW, newSec: 300 }).map((m) => m.id), ["m1"]);
}

// eventSummary nesie confirmation/identity časy + selection ID + semantics + removed selections
{
  const ev = eventSummary({
    now: NOW, bookmaker: "FortunaSK", source: "prematch", id: "42", sport: "soccer", sport_raw: "Football",
    competition: "Liga", competition_id: "c1", start: NOW + 3600, live: true, status: "open", complete: true,
    declared_markets: 1, confirmed_at: NOW - 10, max_age: 120, source_ts: NOW - 20, received_at: NOW - 5,
    removed_at: null, source_state: { usable: true, state: "ok", reasons: [] }, also_in: [],
    markets: [{ id: "m1", name: "1X2", type_id: "h2h", status: "open", key: "h2h", expires: NOW + 110, observed_at: NOW - 20,
      confirmed_at: NOW - 10, source_ts: NOW - 30, transport: "ws", max_age: 120, new_at: NOW - 5,
      semantics: { family: "winner", way: 3, period: "full", scope: "match", unit: null, line: null, side: null },
      selections: [{ id: "s1", name: "A", role: "home", price: 2.1, status: "open", offered: true, move: [2.0, 2.1, NOW - 3], new_at: NOW - 5 }],
      removed_selections: [{ id: "s9", name: "Starý", price: 1.5, removed_at: NOW - 60 }] }],
    gone: [], history: [],
  });
  const m = ev.markets[0];
  assert.equal(m.confirmed_at, NOW - 10);
  assert.equal(m.observed_at, NOW - 20);
  assert.equal(m.source_ts, NOW - 30);
  assert.equal(m.transport, "ws");
  assert.equal(m.semantics.family, "winner");
  assert.equal(m.selections[0].id, "s1");
  assert.equal(m.removedSelections[0].id, "s9");
  assert.equal(semanticsText(m.semantics), "Víťaz / 1X2 (3-cestný) · full · match");
  assert.equal(semanticsText(null), "—");
}

// resolutionSummary: excluded nesú copies
{
  const r = resolutionSummary({ now: NOW, markets: [], carriers: [],
    excluded_markets: [{ id: "m2", reason: "stale", copies: ["prematch", "live"], detail: "x" }] });
  assert.deepEqual(r.excluded[0].copies, ["prematch", "live"]);
  assert.equal(r.excluded[0].reason, "stale");
}

// older history paging + odds-row hook
{
  const merged = mergeOlderHistory([{ q: 10 }, { q: 9 }], [{ q: 9 }, { q: 8 }, { q: 7 }]);
  assert.deepEqual(merged.map((e) => e.q), [10, 9, 8, 7]);
  const calls = [];
  const page = await loadOlderHistory({ bookmaker: "FortunaSK", source: "prematch", fixtureId: "42", before: 9,
    get: async (p) => { calls.push(p); return { entries: [{ q: 8 }] }; } });
  assert.deepEqual(calls, ["/api/feed?bk=FortunaSK&fid=42&src=prematch&before=9&limit=200"]);
  assert.deepEqual(page, [{ q: 8 }]);
  // skipResolution: žiadny GET /api/resolution (unified view ho už zobrazuje)
  const calls2 = [];
  const skipped = await loadEventDiagnostic({ bookmaker: "FortunaSK", source: "prematch", fixtureId: "42", skipResolution: true,
    get: async (p) => { calls2.push(p); return p.startsWith("/api/event") ? { id: "42" } : { sources: [] }; } });
  assert.ok(!calls2.some((p) => p.startsWith("/api/resolution")), calls2.join(","));
  assert.equal(skipped.resolution, null);
  assert.equal(skipped.resolutionError, null);
}

console.log("event_diag.test.mjs OK");
