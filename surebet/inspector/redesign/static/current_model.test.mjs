// node surebet/inspector/redesign/static/current_model.test.mjs
import assert from "node:assert/strict";
import { readCurrent, readOperatorCurrent, validEventUrl } from "./current_model.js";
import { BOOK_ORDER, bookInfo, bookKey, sportInfo } from "./core.js";

const T = 1_800_000_000;
const startIso = new Date((T + 3600) * 1000).toISOString();
const leg = (o = {}) => ({
  bookmaker: "FortunaSK", outcome: "home", price: 2.1, stake: 10, updated: T - 5,
  source: "src1", fixture: "fx1", market_id: "mw", selection_id: "home",
  trace: "src1|mw|home", expires: T + 300, ...o,
});
const row = (o = {}) => ({
  key: "k1", profit: 5, sport: "tennis", league: "ATP", live: false, score: null, clock: null,
  home: "A", away: "B", start: startIso, market: "Víťaz zápasu", canonical_market: "h2h",
  total_stake: 20, klass: "confirmed", settlement: "verified", basis: "strict",
  identity_verified: true, identity_valid_until: T + 3600, first_seen: T - 100,
  expires_at: T + 25, payout_basis: "market_outcomes",
  legs: [leg(), leg({ bookmaker: "TipsportSK", outcome: "away", price: 2.2, source: "src2", fixture: "fx2", selection_id: "away", trace: "src2|mw|away" })],
  ...o,
});
const envelope = (rows, o = {}) => ({
  source: "scanner.prematch", state: "available", reason: "ok", count: rows.length,
  as_of: T - 5, expires_at: T + 25, opportunities: rows, ...o,
});

// Server a prehliadač nemusia mať zhodné hodiny. Prenos nesmie predĺžiť dôkaz.
for (const requested of [T - 3600, T + 3600]) {
  const active = row({ state: "active", lane: "A", event: { sport: "tennis" },
    actionable: true, settlement_status: "compatible", actionable_until: T + 15,
    identity_valid_until: T + 4, match_confidence: { score: 100 } });
  const payload = { now: T, running: true, opportunities: [active, { ...active, key: "p", actionable: false }] };
  const view = readOperatorCurrent(payload, requested, requested + 1);
  assert.equal(view.rows[0].identity_valid_until, requested + 4);
  assert.equal(view.rows[0].expires_at, requested + 4);
  assert.equal(view.preliminary[0].identity_valid_until, requested + 4);
  const delayed = readOperatorCurrent(payload, requested, requested + 4);
  assert.equal(delayed.rows.length, 0);
  assert.ok(delayed.preliminary.every((r) => !r.identity_verified));
  assert.equal(readOperatorCurrent(payload, requested, requested + 30).state, "unavailable");
}

// available: adaptácia na pohľad arbitrage.js, first_seen a surový riadok zachované
{
  const raw = row();
  const { state, rows } = readCurrent(envelope([raw]), T);
  assert.equal(state, "available");
  assert.equal(rows.length, 1);
  const r = rows[0];
  assert.equal(r.event.home, "A");
  assert.equal(r.event.start, T + 3600);
  assert.equal(r.market, "h2h");
  assert.equal(r.first_seen, T - 100);
  assert.equal(r.active_since, T - 100);
  assert.equal(r.scannerRow, raw);
  assert.equal(r.legs[0].book, "fortuna");
  assert.equal(r.legs[1].book, "tipsport");
  assert.equal(r.legs[0].selection_name, "Domáci");
  assert.equal(r.legs[1].selection_name, "Hostia");
  assert.equal(r.actionable, true);
  assert.equal(r.payout_basis, "market_outcomes");
  assert.equal(r.legs[0].event_name, null);       // natívny názov chýba -> null, nie normalizovaný
  assert.equal(r.legs[0].native_event.home, null);
  assert.equal(r.legs[0].native_event.competition, null);
  assert.equal(r.legs[0].native_event.start_at, null);
  assert.equal(r.legs[0].market_name, null);
  assert.equal(r.checks, null);                   // žiadny vymyslený počet kontrol (null z Scanner riadku)
  assert.equal(r.legs[0].deep_link, null);        // explicitne null, nie zdedený {...leg}
}

// dva riadky: exspirácia jedného neskryje druhý; obal expiruje nezávisle
{
  const early = row({ key: "early", expires_at: T + 5 });
  const late = row({ key: "late", expires_at: T + 20 });
  let out = readCurrent(envelope([early, late]), T);
  assert.equal(out.rows.length, 2);
  out = readCurrent(envelope([early, late]), T + 6);
  assert.equal(out.state, "available");
  assert.deepEqual(out.rows.map((r) => r.key), ["late"]);
  assert.equal(readCurrent(envelope([early, late]), T + 25).state, "unavailable");
}

// nedostupné nikdy nie je prázdne a naopak
assert.deepEqual(readCurrent({ ...envelope([]), state: "empty" }, T), { state: "empty", rows: [] });
assert.equal(readCurrent({ ...envelope([row()]), state: "unavailable" }, T).state, "unavailable");
assert.equal(readCurrent(envelope([row({ expires_at: T - 1 })]), T).state, "unavailable");
assert.equal(readCurrent(envelope([row()], { source: "other" }), T).state, "unavailable");
assert.equal(readCurrent(null, T).state, "unavailable");
assert.equal(readCurrent(envelope([row()]), NaN).state, "unavailable");

// obal s nesprávnou exspiráciou (najskorší riadok) je neplatný
assert.equal(readCurrent(envelope([row()], { expires_at: T + 5 }), T).state, "unavailable");

// bez kanonického trhu engine nedokázal payout_basis -> riadok zostáva, ale neoptimalizovateľný
{
  const raw = row({ canonical_market: undefined, payout_basis: null });
  const { rows } = readCurrent(envelope([raw]), T);
  assert.equal(rows[0].payout_basis, null);
}

// odkaz len z úplného overeného deep_link; čiastočný/invalid -> null, nikdy zdedený
{
  const raw = row();
  raw.legs[0].link = "https://evil.example/raw";
  raw.legs[0].event_link = "https://evil.example/event";
  raw.legs[0].deep_link = { schema: "surebet-deeplink/1", bookmaker: "FortunaSK", native_event_id: "fx1",
    native_market_id: "mw", native_selection_id: "home",
    event_url: "https://www.ifortuna.sk/zapas/1", limitations: [] };
  const { rows } = readCurrent(envelope([raw]), T);
  assert.equal(rows[0].legs[0].deep_link.event_url, "https://www.ifortuna.sk/zapas/1");
  assert.equal(rows[0].legs[1].deep_link, null);
  for (const bad of ["https://evil.example/match/1", "https://www.ifortuna.sk/",
    "https://www.ifortuna.sk/zapas/1?%74oken=synthetic", "https://ifortuna.sk/zapas/1#sid=synthetic"]) {
    raw.legs[0].deep_link.event_url = bad;
    assert.equal(readCurrent(envelope([raw]), T).rows[0].legs[0].deep_link, null, bad);
  }
  raw.legs[0].deep_link = { event_url: "https://www.ifortuna.sk/zapas/1" }; // bez proof polí
  assert.equal(readCurrent(envelope([raw]), T).rows[0].legs[0].deep_link, null);
  raw.legs[0].deep_link = { schema: "surebet-deeplink/1", bookmaker: "FortunaSK", native_event_id: "OTHER",
    native_market_id: "mw", native_selection_id: "home", event_url: "https://www.ifortuna.sk/zapas/1" };
  assert.equal(readCurrent(envelope([raw]), T).rows[0].legs[0].deep_link, null);
  raw.legs[0].deep_link = { schema: "surebet-deeplink/1", bookmaker: "FortunaSK", native_event_id: "fx1",
    native_market_id: "mw", native_selection_id: "home", event_url: "javascript:alert(1)" };
  assert.equal(readCurrent(envelope([raw]), T).rows[0].legs[0].deep_link, null);
}

// natívne názvy sa preberajú len z polí nohy; bez selection_name explicitný fallback
{
  const raw = row();
  raw.legs[0].event_name = "Native Home - Native Away";
  raw.legs[0].market_name = "Native market";
  raw.legs[0].home = "Native Home"; raw.legs[0].away = "Native Away";
  raw.legs[0].competition = "Native comp"; raw.legs[0].start_at = T + 7200;
  const { rows } = readCurrent(envelope([raw]), T);
  assert.equal(rows[0].legs[0].event_name, "Native Home - Native Away");
  assert.equal(rows[0].legs[0].market_name, "Native market");
  assert.deepEqual(rows[0].legs[0].native_event,
    { home: "Native Home", away: "Native Away", competition: "Native comp", start_at: T + 7200 });
  assert.equal(rows[0].legs[1].selection_name, "Hostia"); // odvodené z outcome, nie natívne
  const fallback = row();
  delete fallback.legs[0].outcome;
  fallback.legs[0].selection_name = undefined;
  assert.equal(readCurrent(envelope([fallback]), T).rows.length, 0); // bez outcome riadok padá celý
}

// jeden malformátovaný alebo neznámy riadok neskryje platného peera
{
  const bad = row({ key: "bad", start: "not-a-date" });
  const good = row({ key: "good" });
  const out = readCurrent(envelope([bad, good]), T);
  assert.equal(out.state, "available");
  assert.deepEqual(out.rows.map((r) => r.key), ["good"]);
  const unknownBook = row({ key: "ub", legs: [leg({ bookmaker: "Bet365" }),
    leg({ bookmaker: "TipsportSK", outcome: "away", source: "src2", fixture: "fx2", selection_id: "away", trace: "src2|mw|away" })] });
  assert.deepEqual(readCurrent(envelope([unknownBook, good]), T).rows.map((r) => r.key), ["good"]);
}

// 7. stávkovka MonacoBetSK + hokej (icehockey): rowUsable prijme platný riadok aj bez event_url
{
  assert.ok(BOOK_ORDER.includes("monacobet"));
  assert.equal(bookKey("MonacoBetSK"), "monacobet");
  assert.equal(bookKey("monacobet.sk"), "monacobet");
  assert.equal(bookKey("monacobet"), "monacobet");
  assert.equal(bookInfo("MonacoBetSK").name, "MonacoBet");
  assert.equal(sportInfo("icehockey").label, "Hokej");
  assert.equal(sportInfo("icehockey").icon, "hockey");

  assert.equal(validEventUrl("https://kurzy.monacobet.sk/zapas/123", "monacobet"), true);
  assert.equal(validEventUrl("https://monacobet.sk/sport/123", "monacobet"), true);
  assert.equal(validEventUrl("https://ibet-monaco.dualsoft.bet/event/123", "monacobet"), true);
  assert.equal(validEventUrl("https://evil.example/zapas/123", "monacobet"), false);
  assert.equal(validEventUrl(null, "monacobet"), false);

  const monacoLeg = leg({
    bookmaker: "MonacoBetSK", outcome: "away", price: 2.2,
    source: "prematch", fixture: "m123", selection_id: "away", trace: "prematch|mw|away",
    deep_link: {
      schema: "surebet-deeplink/1", bookmaker: "MonacoBetSK",
      native_event_id: "m123", native_market_id: "mw", native_selection_id: "away",
      event_url: null, capabilities: { event_link: false },
      limitations: ["iframe_portal_only", "event_url_unverified"],
    },
  });
  const monacoRow = row({ key: "k-monaco", sport: "icehockey", legs: [leg(), monacoLeg] });
  const out = readCurrent(envelope([monacoRow]), T);
  assert.equal(out.state, "available");
  assert.equal(out.rows.length, 1);
  assert.equal(out.rows[0].legs[1].book, "monacobet");
  assert.equal(out.rows[0].legs[1].deep_link, null);

  // Aj keď by mal MonacoBetSK event_url, ale capabilities.event_link !== true, deep_link ostane null
  const withDisabledCap = row({
    key: "k-monaco-cap",
    legs: [leg(), {
      ...monacoLeg,
      deep_link: { ...monacoLeg.deep_link, event_url: "https://kurzy.monacobet.sk/zapas/123", capabilities: { event_link: false } },
    }],
  });
  const outCap = readCurrent(envelope([withDisabledCap]), T);
  assert.equal(outCap.rows.length, 1);
  assert.equal(outCap.rows[0].legs[1].deep_link, null);
}

console.log("current_model: OK");
