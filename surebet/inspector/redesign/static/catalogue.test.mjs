// Offline testy catalogue.js (bez DOM, bez siete).
// Spustenie: node surebet/inspector/redesign/static/catalogue.test.mjs
import assert from "node:assert/strict";
import {
  cataloguePath, catalogueRows, oddsPath, oddsRows, oddsEventSelection,
  resolutionPreview, groupCatalogue, facetValues, sportKeyOf, CATALOGUE_PAGE,
} from "./catalogue.js";

// --- cesty: bk escapované, limit clampnutý (server limit 1..5000) ----------
assert.equal(cataloguePath("Synottip"), "/api/tree?bk=Synottip");
assert.throws(() => cataloguePath("Tipos&version=0"));
assert.equal(oddsPath("NikeSK"), "/api/odds?bk=NikeSK&q=&limit=500");
assert.equal(oddsPath("NikeSK", { q: "Žilina / Košice", limit: 50 }),
  "/api/odds?bk=NikeSK&q=%C5%BDilina%20%2F%20Ko%C5%A1ice&limit=50");
assert.equal(oddsPath("Tipos", { limit: 0 }), "/api/odds?bk=Tipos&q=&limit=1");
assert.equal(oddsPath("Tipos", { limit: 99999 }), "/api/odds?bk=Tipos&q=&limit=5000");
assert.equal(oddsPath("Tipos", { limit: "x" }), "/api/odds?bk=Tipos&q=&limit=500");
assert.throws(() => oddsPath("Tipos&limit=1"));

// --- natívny strom: hľadanie (pôvodné správanie) ----------------------------
const quiet = { id: "1", src: "archive", name: "Žilina – Košice", comp: "Liga", sport: "football", markets: 2, live: false };
const live = { id: "2", src: "live", name: "Iný zápas", comp: "Liga", sport: "football", live: true, start: 100 };
const removed = { id: "3", src: "live", name: "Starý zápas", comp: "Pohár", sport: "hockey", live: false, removed: 42 };
const rawSport = { id: "4", src: "prematch", name: "Ping pong", comp: "", sport: null, sport_raw: "Table Tennis", live: false };
const data = { now: 1000, events: [quiet, live, removed, rawSport] };
assert.throws(() => catalogueRows({ events: [{ id: "bad" }] }));
assert.deepEqual(catalogueRows(data, "  ŽILINA "), [quiet]);
assert.deepEqual(catalogueRows(data, "1"), [quiet]); // id hľadá v id (quiet id=1); live má id=2
assert.equal(catalogueRows(data, "2").length, 1);
assert.throws(() => catalogueRows({ same: true }));
assert.throws(() => catalogueRows(null));

// --- filtre: mode / removed / sport / comp (defaulty: all + odstránené idú) -
assert.deepEqual(catalogueRows(data, "", { mode: "live" }), [live]);
assert.deepEqual(catalogueRows(data, "", { mode: "prematch" }), [quiet, removed, rawSport]);
assert.deepEqual(catalogueRows(data, "", { removed: false }), [quiet, live, rawSport]);
assert.deepEqual(catalogueRows(data, "", { mode: "prematch", removed: false }), [quiet, rawSport]);
assert.deepEqual(catalogueRows(data, "", { sport: "football" }), [quiet, live]);
assert.deepEqual(catalogueRows(data, "", { sport: "Table Tennis" }), [rawSport]); // raw sport fallback
assert.deepEqual(catalogueRows(data, "", { sport: "hockey" }), [removed]);
assert.deepEqual(catalogueRows(data, "", { comp: "Liga" }), [quiet, live]);
assert.deepEqual(catalogueRows(data, "zápas", { mode: "live" }), [live]); // search + filter spolu
assert.throws(() => catalogueRows(data, "", { mode: "maybe" }));

// --- facet hodnoty + kľúč športu --------------------------------------------
assert.equal(sportKeyOf(quiet), "football");
assert.equal(sportKeyOf(rawSport), "Table Tennis");
assert.equal(sportKeyOf({}), "");
assert.deepEqual(facetValues(data.events, "sport"), ["Table Tennis", "football", "hockey"]);
assert.deepEqual(facetValues(data.events, "comp"), ["Liga", "Pohár"]); // prázdna súťaž vynechaná
assert.deepEqual(facetValues(data.events.filter((e) => sportKeyOf(e) === "football"), "comp"), ["Liga"]);

// --- zoskupenie šport → súťaž: poradie športov podľa počtu, LIVE/odstránené --
{
  const groups = groupCatalogue(data.events);
  assert.deepEqual(groups.map((g) => g.sportKey), ["football", "Table Tennis", "hockey"].sort((a, b) =>
    (data.events.filter((e) => sportKeyOf(e) === b).length - data.events.filter((e) => sportKeyOf(e) === a).length) || a.localeCompare(b)));
  const football = groups.find((g) => g.sportKey === "football");
  assert.equal(football.count, 2);
  assert.equal(football.liveCount, 1);
  assert.deepEqual(football.comps.map((c) => c.comp), ["Liga"]);
  // poradie riadkov: LIVE pred PREMATCH, odstránené posledné, potom štart
  assert.deepEqual(football.comps[0].rows.map((r) => r.id), ["2", "1"]);
  const hockey = groups.find((g) => g.sportKey === "hockey");
  assert.equal(hockey.comps[0].rows[0].id, "3");
  assert.equal(hockey.liveCount, 0); // odstránený LIVE sa neráta
}
assert.equal(CATALOGUE_PAGE, 50);

// --- zjednotené kurzy: normalizácia riadkov, vyradené NIE sú filtrované -----
const oddsData = {
  now: 1000, total: 2,
  events: [
    { id: "f1", name: "A – B", home: "A", away: "B", sport: "football", comp: "Liga", start: 2000, live: false,
      header: "prematch", reason: null, markets: 5, excluded_markets: 1, streams: ["prematch", "live"], available_streams: 2 },
    { id: "f2", name: "C – D", home: "C", away: "D", sport: "hockey", comp: "Pohár", start: null, live: true,
      header: "live", reason: "unusable_source", markets: 0, excluded_markets: 3, streams: ["live"], available_streams: 0 },
  ],
};
{
  const rows = oddsRows(oddsData);
  assert.equal(rows.length, 2); // vyradený (reason) riadok ostáva v prehľade
  assert.equal(rows[1].excluded, true);
  assert.equal(rows[1].reason, "unusable_source");
  assert.equal(rows[0].excluded, false);
  assert.equal(rows[0].excludedMarkets, 1);
  assert.equal(rows[0].streamsTotal, 2);
  assert.equal(rows[0].streamsAvailable, 2);
}
assert.throws(() => oddsRows({ total: 1 }));
assert.throws(() => oddsRows({ events: [{ name: "bez id" }] }));
assert.throws(() => oddsRows(null));

// Rozlíšenie aj natívny detail musia ostať na rovnakej stávkovke a ID zápasu.
assert.deepEqual(
  oddsEventSelection({ id: "f1", header: "prematch" }, "NikeSK"),
  { bookmaker: "NikeSK", source: "prematch", fixtureId: "f1" });
assert.deepEqual(
  oddsEventSelection({ id: "f1", streams: ["live"], bookmaker: "Tipos" }, "NikeSK"),
  { bookmaker: "NikeSK", source: "live", fixtureId: "f1" });
assert.equal(oddsEventSelection({ id: "f1" }, "NikeSK"), null); // chýba zdroj
assert.equal(oddsEventSelection({ id: "", header: "live" }, "NikeSK"), null);
assert.equal(oddsEventSelection({ id: "f1", header: "live" }, ""), null);
assert.equal(oddsEventSelection(null, "NikeSK"), null);

// --- resolution preview: nosiče, trhy a VYRADENÉ trhy (nič sa nestranní) -----
{
  const res = {
    now: 1000, bookmaker: "NikeSK", id: "f2", live: true, header: "live", reason: "unusable_source",
    detail: "zdroj nepoužiteľný", fixture_rejection: null,
    carriers: [{ stream: "live", available: false, why: ["stale"], live: true, confirmed_at: 900, complete: false, markets: 4, priority: 2, name: "C – D" }],
    markets: [{ id: "m1", name: "1X2", status: "open", key: "1x2", why: null, detail: null, stream: "live", copies: ["live"], confirmed_at: 900,
      selections: [{ id: "s1", name: "1", role: "home", price: 2.1, status: "open", offered: true }] }],
    excluded_markets: [{ id: "m9", reason: "no_semantics", detail: "x", copies: ["live", "prematch"] }, { id: "m8", reason: "stale", stream: "live" }],
  };
  const p = resolutionPreview(res);
  assert.equal(p.header, "live");
  assert.equal(p.reason, "unusable_source");
  assert.equal(p.carriers.length, 1);
  assert.equal(p.carriers[0].available, false);
  assert.deepEqual(p.carriers[0].why, ["stale"]);
  assert.equal(p.markets[0].key, "1x2");
  assert.equal(p.markets[0].selections[0].price, 2.1);
  assert.equal(p.excluded.length, 2);
  assert.deepEqual(p.excluded[0].copies, ["live", "prematch"]);
  assert.equal(p.excluded[1].stream, "live");
}
assert.equal(resolutionPreview(null), null);
assert.deepEqual(resolutionPreview({}).excluded, []);
assert.deepEqual(resolutionPreview({}).carriers, []);
assert.deepEqual(resolutionPreview({}).markets, []);

console.log("catalogue: OK");
