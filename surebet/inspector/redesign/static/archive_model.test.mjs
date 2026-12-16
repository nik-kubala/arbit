// node surebet/inspector/redesign/static/archive_model.test.mjs
import assert from "node:assert/strict";
import {
  DEFAULT_FILTERS, browseParams, browseUrl, recentUrl, groupUrl, episodeUrl,
  facetList, parseProfit, durationSec, legUpdatedAt, legsOf, eventTitle,
  stateLabel,
} from "./archive_model.js";

// 1) parametre /browse: športy + vylúčené stávkovky ako natívne ID, ROI v %, state/sort/limit
{
  const p = browseParams({
    ...DEFAULT_FILTERS, sports: ["tennis", "football"], excludeBooks: ["nike", "fortuna"],
    minProfit: "2,5", maxProfit: "10", state: "ended", sort: "newest", limit: 50,
  });
  assert.deepEqual(p, {
    sports: "football,tennis", exclude_books: "FortunaSK,NikeSK",
    min_profit: "2.5", max_profit: "10", state: "ended", sort: "newest", limit: "50",
  });
  assert.equal(browseParams({ ...DEFAULT_FILTERS, minProfit: "abc" }).min_profit, undefined);
  assert.equal(new URL(browseUrl(DEFAULT_FILTERS), "http://localhost").searchParams.get("state"), "ended");
  assert.equal(browseParams(DEFAULT_FILTERS).sports, undefined);
  const search = new URL(browseUrl({ ...DEFAULT_FILTERS, q: "  Žilina %_  " }, "cursor"), "http://localhost").searchParams;
  assert.equal(search.get("q"), "Žilina %_");
  assert.equal(search.get("cursor"), "cursor");
  assert.equal(browseParams({ ...DEFAULT_FILTERS, q: " " }).q, undefined);
}

// 2) kurzory sa posielajú bez úpravy; group detail štartuje stable=1, pokračovanie bez neho
{
  const cur = "a".repeat(32) + ".20";
  assert.ok(browseUrl(DEFAULT_FILTERS, cur).includes(`cursor=${cur}`));
  assert.ok(browseUrl(DEFAULT_FILTERS).includes("limit=20"));
  assert.ok(groupUrl("gk1").includes("stable=1") && groupUrl("gk1").includes("group_key=gk1"));
  const gep = '["gep",7,42]';
  const next = groupUrl("gk1", gep);
  assert.ok(next.includes(encodeURIComponent(gep)) && !next.includes("stable"));
  assert.ok(recentUrl(null, 20).includes("/recent?limit=20"));
  assert.ok(recentUrl('["recent",1,2,3]').includes("cursor="));
  assert.ok(episodeUrl(7, "[1,2]").includes("before_cursor="), episodeUrl(7, "[1,2]"));
}

// 3) ROI parsing: čiarka aj bodka, prázdne = null, nečíselné = NaN
{
  assert.equal(parseProfit(""), null);
  assert.equal(parseProfit(" 3,5 "), 3.5);
  assert.equal(parseProfit("3.5"), 3.5);
  assert.ok(Number.isNaN(parseProfit("abc")));
}

// 4) facety: počty zostupne; vybraný šport bez zhody ostáva viditeľný s nulou
{
  const f = facetList({ tennis: 3, football: 10, hockey: 10 }, ["tennis", "mma"]);
  assert.deepEqual(f.map((x) => x.key), ["football", "hockey", "tennis", "mma"]);
  assert.equal(f.find((x) => x.key === "mma").count, 0);
  assert.equal(f.find((x) => x.key === "tennis").selected, true);
  assert.equal(f.find((x) => x.key === "football").selected, false);
  assert.deepEqual(facetList(null, []), []);
}

// 5) trvanie: otvorená skupina do as_of, ukončená do ended_at; chýbajúce časy → null
{
  assert.equal(durationSec({ since: 100, active: true }, 260), 160);
  assert.equal(durationSec({ since: 100, active: false, ended_at: 220 }, 999), 120);
  assert.equal(durationSec({ since: 100, active: false }, 999), null);
  assert.equal(durationSec({}, 999), null);
}

// 6) čas nohy sa nikdy nevymýšľa; legs/event z latest summary
{
  assert.equal(legUpdatedAt({ updated: 123 }), 123);
  assert.equal(legUpdatedAt({}), null);
  assert.equal(legUpdatedAt(null), null);
  assert.deepEqual(legsOf({ latest: { legs: [{ bookmaker: "FortunaSK" }] } }), [{ bookmaker: "FortunaSK" }]);
  assert.deepEqual(legsOf({ episodes: [{ latest: { legs: [1] } }] }), [1]);
  assert.deepEqual(legsOf({}), []);
  assert.equal(eventTitle({ home: "A", away: "B" }), "A – B");
  assert.equal(eventTitle({}, "fb"), "fb");
  assert.match(stateLabel("active"), /Otvorená/);
  assert.doesNotMatch(stateLabel("active"), /akčná|vkladaj/i);
}

// 7) 7. stávkovka MonacoBetSK v natívnom mapovaní filtra archívu
{
  const p = browseParams({ ...DEFAULT_FILTERS, excludeBooks: ["monacobet", "fortuna"] });
  assert.equal(p.exclude_books, "FortunaSK,MonacoBetSK");
}

console.log("archive_model.test.mjs OK");
