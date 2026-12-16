// Node unit tests for shared zero-build freshness helper (surebet/inspector/static/freshness.js).
// Run: node --test surebet/inspector/static/freshness.node-test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(HERE, "freshness.js"), "utf8");
new Function(src)();
const SF = globalThis.SurebetFreshness;

const NOW = 1_800_000_000;
const POLICY = { latency_warn_soft_sec: 10, latency_warn_hard_sec: 15 };

function makeLeg(bookmaker, outcome, updated, extra = {}) {
  return {
    bookmaker,
    outcome,
    price: 2.1,
    updated,
    fixture: `fx-${bookmaker}`,
    market_id: "m1",
    selection_id: `s-${outcome}`,
    ...extra,
  };
}

function makeOpp(over = {}) {
  return {
    key: "k-test",
    state: "active",
    live: false,
    profit: 3.5,
    actionable: false,
    actionable_until: null,
    identity_verified: true,
    identity_valid_until: NOW + 600,
    revalidation: { status: "detected", legs: [] },
    legs: [
      makeLeg("NikeSK", "home", NOW - 12),
      makeLeg("Tipos", "away", NOW - 150.34),
    ],
    ...over,
  };
}

test("formatAge: clean Slovak integer durations, zero raw floats, prefix support", () => {
  assert.equal(SF.SCHEMA_VERSION, 1);
  assert.equal(SF.formatAge(0), "0 s");
  assert.equal(SF.formatAge(4.2), "4 s");
  assert.equal(SF.formatAge(12), "12 s");
  assert.equal(SF.formatAge(59.4), "59 s");
  assert.equal(SF.formatAge(59.6), "1 m");
  assert.equal(SF.formatAge(60), "1 m");
  assert.equal(SF.formatAge(65), "1 m 5 s");
  assert.equal(SF.formatAge(90), "1 m 30 s");
  assert.equal(SF.formatAge(150.34), "2 m 30 s");
  assert.equal(SF.formatAge(300), "5 m");
  assert.equal(SF.formatAge(3600), "1 h");
  assert.equal(SF.formatAge(3665), "1 h 1 m");
  assert.equal(SF.formatAge(90000), "1 d 1 h");
  assert.equal(SF.formatAge(12, { prefix: "pred " }), "pred 12 s");
  assert.equal(SF.formatAge(90, { prefix: "pred " }), "pred 1 m 30 s");
  for (const bad of [null, undefined, "", NaN, Infinity, -1, true, false]) {
    assert.equal(SF.formatAge(bad), "–");
    assert.equal(SF.formatAge(bad, { prefix: "pred " }), "–");
  }
});

test("evaluateReactionWindow: passive catalog never alarms; 10s elevated / 15s expired with clean copy", () => {
  const passive1 = SF.evaluateReactionWindow(150.34, POLICY, { confirmed: false });
  assert.equal(passive1.applicable, false);
  assert.equal(passive1.zone, "waiting");
  assert.equal(passive1.level, "passive");
  assert.equal(passive1.tone, "neutral");
  assert.equal(passive1.warning, null);
  assert.equal(passive1.banner_sk, null);

  const passive2 = SF.evaluateReactionWindow(250, POLICY, { phase: "passive_catalog" });
  assert.equal(passive2.warning, null);

  const ok = SF.evaluateReactionWindow(4.1, POLICY);
  assert.equal(ok.zone, "optimal");
  assert.equal(ok.tone, "ok");
  assert.equal(ok.badge_sk, "Potvrdené pred 4 s · reakčné okno OK");
  assert.equal(ok.banner_sk, null);
  assert.equal(ok.warning, null);

  const elev = SF.evaluateReactionWindow(12.2, POLICY);
  assert.equal(elev.zone, "elevated");
  assert.equal(elev.tone, "warn");
  assert.equal(elev.badge_sk, "Potvrdené pred 12 s · spomaľuje sa");
  assert.ok(elev.banner_sk.includes("12 s") && elev.banner_sk.includes("> 10 s"));
  assert.ok(!/simuláci|kalibrovan|12\.2|kritický vek/i.test(elev.banner_sk));
  assert.equal(elev.warning.field, "policy_latency_soft_warn");

  const exp = SF.evaluateReactionWindow(18.4, POLICY);
  assert.equal(exp.zone, "expired");
  assert.equal(exp.tone, "bad");
  assert.equal(exp.badge_sk, "Potvrdenie vypršalo (18 s > 15 s) — nutná nová kontrola");
  assert.ok(exp.banner_sk.includes("18 s > 15 s"));
  assert.ok(!/simuláci|kalibrovan|18\.4|kritický vek/i.test(exp.banner_sk));
  assert.equal(exp.warning.field, "policy_latency_hard_warn");

  const expNull = SF.evaluateReactionWindow(null, POLICY, { expired: true });
  assert.equal(expNull.zone, "expired");
  assert.equal(expNull.badge_sk, "Potvrdenie vypršalo (> 15 s) — nutná nová kontrola");

  const estOk = SF.evaluateReactionWindow(5, POLICY, { estimated: true });
  assert.equal(estOk.badge_sk, "Overené pred 5 s · bez garancie");
  const estElev = SF.evaluateReactionWindow(12, POLICY, { estimated: true });
  assert.equal(estElev.badge_sk, "Overené pred 12 s · spomaľuje sa (bez garancie)");
});

test("Scenario 1: un-revalidated passive quote at 150.34 s stays neutral waiting (no critical alarm)", () => {
  const opp = makeOpp();
  const res = SF.classifyOpportunityFreshness(opp, POLICY, NOW);
  assert.equal(res.phase, "passive_catalog");
  assert.equal(res.reaction_zone, "waiting");
  assert.equal(res.tone, "neutral");
  assert.equal(res.reaction_window_applicable, false);
  assert.equal(res.passive_within_ttl, true);
  assert.equal(res.badge_sk, "Čaká na potvrdenie · vek v ponuke 2 m 30 s");
  assert.equal(res.banner_sk, null);
  assert.equal(res.warning, null);
  assert.ok(!/150\.34|kritický|simuláci/i.test(res.badge_sk));

  // Exceeding 300 s candidate TTL gives honest warn banner (never claiming reaction-window break-even)
  const stalePassive = makeOpp({
    legs: [makeLeg("NikeSK", "home", NOW - 15), makeLeg("TipsportSK", "away", NOW - 340)],
  });
  const staleRes = SF.classifyOpportunityFreshness(stalePassive, POLICY, NOW);
  assert.equal(staleRes.phase, "passive_catalog");
  assert.equal(staleRes.passive_within_ttl, false);
  assert.equal(staleRes.tone, "warn");
  assert.equal(staleRes.banner_sk, "Starší kurz v ponuke (> 5 m) — pred stávkou overte kurzy.");
});

test("Scenario 2 & 3: confirmed quote ticks cleanly 4 s (ok) -> 12 s (elevated) -> 18 s (expired >15 s) -> 32 s (TTL expired)", () => {
  const confTs = NOW - 4;
  const opp = makeOpp({
    actionable: true,
    actionable_until: confTs + 30,
    confirmed_at: confTs,
    revalidation: {
      status: "confirmed",
      legs: [
        { bookmaker: "NikeSK", fixture_id: "fx-NikeSK", market_id: "m1", selection_id: "s-home", confirmed_at: confTs, status: "refreshed" },
        { bookmaker: "Tipos", fixture_id: "fx-Tipos", market_id: "m1", selection_id: "s-away", confirmed_at: confTs, status: "fresh_enough" },
      ],
    },
    legs: [
      makeLeg("NikeSK", "home", NOW - 95),   // passive updated stays 95 s old — must NOT poison reaction window!
      makeLeg("Tipos", "away", NOW - 150.34),
    ],
  });

  const at4 = SF.classifyOpportunityFreshness(opp, POLICY, NOW);
  assert.equal(at4.phase, "confirmed_window");
  assert.equal(at4.reaction_zone, "optimal");
  assert.equal(at4.tone, "ok");
  assert.equal(at4.badge_sk, "Potvrdené pred 4 s · reakčné okno OK");
  assert.equal(at4.banner_sk, null);
  assert.equal(at4.legs[0].revalidation_status, "refreshed");
  assert.equal(at4.legs[1].revalidation_status, "fresh_enough");
  assert.ok(at4.legs[1].tooltip_sk.includes("čerstvý zber"));

  // +8 s later -> 12 s confirmed (elevated)
  const at12 = SF.classifyOpportunityFreshness(opp, POLICY, NOW + 8);
  assert.equal(at12.phase, "confirmed_window");
  assert.equal(at12.reaction_zone, "elevated");
  assert.equal(at12.tone, "warn");
  assert.equal(at12.badge_sk, "Potvrdené pred 12 s · spomaľuje sa");
  assert.ok(at12.banner_sk.includes("spomaľuje sa (> 10 s)"));

  // +14 s later -> 18 s confirmed (> 15 s hard cutoff, still inside 30 s publish TTL)
  const at18 = SF.classifyOpportunityFreshness(opp, POLICY, NOW + 14);
  assert.equal(at18.phase, "confirmed_window");
  assert.equal(at18.reaction_zone, "expired");
  assert.equal(at18.tone, "bad");
  assert.equal(at18.badge_sk, "Potvrdenie vypršalo (18 s > 15 s) — nutná nová kontrola");
  assert.ok(at18.banner_sk.includes("18 s > 15 s"));

  // +28 s later -> 32 s (> 30 s publish TTL & past actionable_until)
  const at32 = SF.classifyOpportunityFreshness(opp, POLICY, NOW + 28);
  assert.equal(at32.phase, "expired");
  assert.equal(at32.reaction_zone, "expired");
  assert.equal(at32.tone, "bad");
  assert.equal(at32.badge_sk, "Potvrdenie vypršalo (32 s > 15 s) — nutná nová kontrola");
});

test("Mixed per-leg freshness (Niké confirmed 4 s vs Tipos passive 20 s) and refreshing / invalidated edge cases", () => {
  const mixedOpp = makeOpp({
    revalidation: { status: "detected", legs: [] },
    legs: [
      makeLeg("NikeSK", "home", NOW - 90, {
        confirmed_at: NOW - 4,
        freshness: {
          bookmaker: "NikeSK",
          phase: "confirmed",
          passive_updated_at: NOW - 90,
          confirmed_at: NOW - 4,
          revalidation_status: "refreshed",
        },
      }),
      makeLeg("Tipos", "away", NOW - 20, {
        confirmed_at: null,
        freshness: {
          bookmaker: "Tipos",
          phase: "passive_catalog",
          passive_updated_at: NOW - 20,
          confirmed_at: null,
          revalidation_status: null,
        },
      }),
    ],
  });
  const sum = SF.summarizeLegsFreshness(mixedOpp, POLICY, NOW);
  assert.equal(sum.mixed, true);
  assert.equal(sum.bottleneck_bookmaker, "Tipos");
  assert.equal(sum.legs[0].tone, "ok");
  assert.equal(sum.legs[0].short_badge_sk, "Niké · potvrdené 4 s");
  assert.equal(sum.legs[1].tone, "neutral");
  assert.equal(sum.legs[1].short_badge_sk, "Tipos · ponuka 20 s");

  const oppFresh = SF.classifyOpportunityFreshness(mixedOpp, POLICY, NOW);
  assert.equal(oppFresh.phase, "passive_catalog");
  assert.equal(oppFresh.tone, "neutral");
  assert.equal(oppFresh.banner_sk, null);

  // Refreshing ignores stale prev.legs confirmed_at
  const refreshingOpp = makeOpp({
    revalidation: {
      status: "refreshing",
      legs: [{ bookmaker: "NikeSK", fixture_id: "fx-NikeSK", market_id: "m1", selection_id: "s-home", confirmed_at: NOW - 40 }],
    },
  });
  const refRes = SF.classifyOpportunityFreshness(refreshingOpp, POLICY, NOW);
  assert.equal(refRes.phase, "revalidation_pending");
  assert.equal(refRes.confirmed_at, null);
  assert.equal(refRes.tone, "info");
  assert.equal(refRes.badge_sk, "Overuje sa… · ponuka 2 m 30 s");
  assert.equal(refRes.banner_sk, null);

  // Invalidated / timeout leg (AG-OPS ep 5300): never emits reaction-window latency alarm
  const invOpp = makeOpp({
    revalidation: {
      status: "invalidated",
      reason: "revalidation_timeout",
      legs: [{ bookmaker: "NikeSK", fixture_id: "fx-NikeSK", market_id: "m1", selection_id: "s-home", confirmed_at: null, quote_updated_at: NOW - 284.15, status: "timeout" }],
    },
  });
  const invRes = SF.classifyOpportunityFreshness(invOpp, POLICY, NOW);
  assert.equal(invRes.phase, "invalidated");
  assert.equal(invRes.reaction_zone, "invalidated");
  assert.equal(invRes.banner_sk, null);
  assert.equal(invRes.warning, null);
  assert.equal(invRes.legs[0].phase, "invalidated");
  assert.equal(invRes.legs[0].short_badge_sk, "Niké · timeout");
  assert.equal(invRes.legs[0].confirmed_at, null);
});

test("Consumes backend additive opp.freshness contract and advances live with nowSec", () => {
  const confAt = NOW - 4;
  const oppWithBackendContract = makeOpp({
    actionable: true,
    actionable_until: confAt + 30,
    freshness_phase: "confirmed_window",
    passive_age_sec: 150.3,
    confirmed_age_sec: 4.0,
    freshness: {
      schema_version: 1,
      as_of: NOW,
      phase: "confirmed_window",
      passive_oldest_updated_at: NOW - 150.34,
      passive_age_sec: 150.3,
      passive_age_label: "2 m 30 s",
      passive_within_ttl: true,
      candidate_ttl_sec: 300,
      confirmed_at: confAt,
      confirmed_age_sec: 4.0,
      confirmed_age_label: "4 s",
      quotes_revalidated: true,
      guarantee_verified: true,
      publish_max_age_sec: 30,
      fresh_enough_sec: 15,
      reaction_soft_sec: 10,
      reaction_hard_sec: 15,
      reaction_window_applicable: true,
      reaction_zone: "optimal",
      severity: "ok",
      bottleneck_bookmaker: "Tipos",
      legs: [
        { bookmaker: "NikeSK", phase: "confirmed", passive_updated_at: NOW - 20, confirmed_at: confAt, revalidation_status: "refreshed" },
        { bookmaker: "Tipos", phase: "confirmed", passive_updated_at: NOW - 150.34, confirmed_at: confAt, revalidation_status: "fresh_enough" },
      ],
    },
  });
  const liveNow = SF.classifyOpportunityFreshness(oppWithBackendContract, POLICY, NOW);
  assert.equal(liveNow.tone, "ok");
  assert.equal(liveNow.badge_sk, "Potvrdené pred 4 s · reakčné okno OK");
  // Without any new poll, advancing wall clock by 9 s transitions live to 13 s (elevated)
  const liveLater = SF.classifyOpportunityFreshness(oppWithBackendContract, POLICY, NOW + 9);
  assert.equal(liveLater.reaction_zone, "elevated");
  assert.equal(liveLater.tone, "warn");
  assert.equal(liveLater.badge_sk, "Potvrdené pred 13 s · spomaľuje sa");
});

test("AG-REVIEW P1-1: fail-closed on missing or clock-ahead (+60 s) confirmed_at and multi-leg masking", () => {
  // evaluateReactionWindow non-passive with null/negative/NaN fails closed to expired/bad
  for (const badAge of [null, undefined, NaN, -1]) {
    const rw = SF.evaluateReactionWindow(badAge, POLICY);
    assert.equal(rw.zone, "expired");
    assert.equal(rw.level, "hard_warn");
    assert.equal(rw.tone, "bad");
    assert.equal(rw.severity, "critical");
    assert.equal(rw.warning.field, "policy_latency_hard_warn");
  }

  // Leg 0 has +60 s clock-ahead confirmed_at, Leg 1 has fresh 2 s confirmed_at -> opp & leg 0 MUST fail closed!
  const clockAheadOpp = makeOpp({
    actionable: true,
    actionable_until: NOW + 28,
    revalidation: {
      status: "confirmed",
      legs: [
        { bookmaker: "NikeSK", fixture_id: "fx-NikeSK", market_id: "m1", selection_id: "s-home", confirmed_at: NOW + 60, status: "refreshed" },
        { bookmaker: "Tipos", fixture_id: "fx-Tipos", market_id: "m1", selection_id: "s-away", confirmed_at: NOW - 2, status: "refreshed" },
      ],
    },
    legs: [
      makeLeg("NikeSK", "home", NOW - 30, { confirmed_at: NOW + 60 }),
      makeLeg("Tipos", "away", NOW - 30, { confirmed_at: NOW - 2 }),
    ],
  });
  const resAhead = SF.classifyOpportunityFreshness(clockAheadOpp, POLICY, NOW);
  assert.equal(resAhead.phase, "expired");
  assert.equal(resAhead.reaction_zone, "expired");
  assert.equal(resAhead.tone, "bad");
  assert.equal(resAhead.severity, "critical");
  assert.equal(resAhead.quotes_revalidated, false);
  assert.equal(resAhead.confirmed_age_sec, null);
  assert.equal(resAhead.bottleneck_bookmaker, "NikeSK");
  assert.equal(resAhead.legs[0].confirmed_age_sec, null);
  assert.equal(resAhead.legs[0].reaction_zone, "expired");
  assert.equal(resAhead.legs[0].tone, "bad");

  // Missing confirmed_at on Leg 0 while Leg 1 is fresh 2 s in confirmed_window -> fail closed!
  const missingLegOpp = makeOpp({
    actionable: true,
    actionable_until: NOW + 28,
    revalidation: {
      status: "confirmed",
      legs: [
        { bookmaker: "Tipos", fixture_id: "fx-Tipos", market_id: "m1", selection_id: "s-away", confirmed_at: NOW - 2, status: "refreshed" },
      ],
    },
    legs: [
      makeLeg("NikeSK", "home", NOW - 30, { confirmed_at: null }),
      makeLeg("Tipos", "away", NOW - 30, { confirmed_at: NOW - 2 }),
    ],
  });
  const resMissing = SF.classifyOpportunityFreshness(missingLegOpp, POLICY, NOW);
  assert.equal(resMissing.phase, "expired");
  assert.equal(resMissing.reaction_zone, "expired");
  assert.equal(resMissing.tone, "bad");
  assert.equal(resMissing.quotes_revalidated, false);
});

test("AG-REVIEW P1-2: manual_review_until & identity_valid_until expiry + quotes_revalidated=false when expired", () => {
  const confAt = NOW - 4;
  const estOpp = makeOpp({
    actionable: false,
    actionable_until: null,
    manual_review_until: NOW + 5,
    identity_valid_until: NOW + 300,
    revalidation: {
      status: "estimated",
      quotes_fresh: true,
      legs: [
        { bookmaker: "NikeSK", fixture_id: "fx-NikeSK", market_id: "m1", selection_id: "s-home", confirmed_at: confAt },
        { bookmaker: "Tipos", fixture_id: "fx-Tipos", market_id: "m1", selection_id: "s-away", confirmed_at: confAt },
      ],
    },
    legs: [
      makeLeg("NikeSK", "home", NOW - 50, { confirmed_at: confAt }),
      makeLeg("Tipos", "away", NOW - 50, { confirmed_at: confAt }),
    ],
  });
  const liveEst = SF.classifyOpportunityFreshness(estOpp, POLICY, NOW);
  assert.equal(liveEst.phase, "estimated_window");
  assert.equal(liveEst.reaction_zone, "optimal");
  assert.equal(liveEst.quotes_revalidated, true);
  assert.equal(liveEst.effective_until, NOW + 5);

  // Advance past manual_review_until (NOW + 6 -> age 10 s <= 15 s, yet manual_review_until elapsed!)
  const expEst = SF.classifyOpportunityFreshness(estOpp, POLICY, NOW + 6);
  assert.equal(expEst.phase, "expired");
  assert.equal(expEst.reaction_zone, "expired");
  assert.equal(expEst.tone, "bad");
  assert.equal(expEst.quotes_revalidated, false);
  assert.equal(expEst.legs[0].reaction_zone, "expired");
  assert.equal(expEst.legs[0].tone, "bad");
  assert.equal(expEst.legs[1].reaction_zone, "expired");
  assert.ok(!expEst.badge_sk.includes("> 15 s"), `early manual expiry at 10 s must not claim > 15 s: ${expEst.badge_sk}`);
});

test("AG-REVIEW P1-3 & P2-1: effectiveHard binding limit, no false inequality at 5 s, no tautological 15 s > 15 s / 10 s (> 10 s)", () => {
  // Early expire at 5 s -> NO "> 15 s" anywhere in status_sk / badge_sk / banner_sk
  const early5 = SF.evaluateReactionWindow(5, POLICY, { publishMaxAgeSec: 30, expired: true });
  assert.equal(early5.zone, "expired");
  assert.equal(early5.status_sk, "Potvrdenie vypršalo (5 s) — nutná nová kontrola");
  assert.equal(early5.badge_sk, "Potvrdenie vypršalo (5 s) — nutná nová kontrola");
  assert.equal(early5.banner_sk, "Potvrdenie vypršalo (5 s) — nutná nová kontrola kurzu pred podaním.");
  assert.ok(!early5.status_sk.includes(">") && !early5.badge_sk.includes(">") && !early5.banner_sk.includes(">"));

  // hard=25, publishMaxAge=15 (ROI >= 10%), age=18 -> cites binding 15 s, NEVER 25 s
  const highRoiPolicy = { latency_warn_soft_sec: 10, latency_warn_hard_sec: 25 };
  const confAt18 = NOW - 18;
  const highRoiOpp = makeOpp({
    profit: 12.0,
    high_roi_review: false,
    actionable: true,
    actionable_until: confAt18 + 15,
    revalidation: {
      status: "confirmed",
      legs: [
        { bookmaker: "NikeSK", fixture_id: "fx-NikeSK", market_id: "m1", selection_id: "s-home", confirmed_at: confAt18 },
        { bookmaker: "Tipos", fixture_id: "fx-Tipos", market_id: "m1", selection_id: "s-away", confirmed_at: confAt18 },
      ],
    },
    legs: [
      makeLeg("NikeSK", "home", NOW - 50, { confirmed_at: confAt18 }),
      makeLeg("Tipos", "away", NOW - 50, { confirmed_at: confAt18 }),
    ],
  });
  const hrRes = SF.classifyOpportunityFreshness(highRoiOpp, highRoiPolicy, NOW);
  assert.equal(hrRes.phase, "expired");
  assert.equal(hrRes.reaction_zone, "expired");
  assert.equal(hrRes.effective_hard_sec, 15);
  assert.equal(hrRes.badge_sk, "Potvrdenie vypršalo (18 s > 15 s) — nutná nová kontrola");
  assert.ok(hrRes.banner_sk.includes("18 s > 15 s") && !hrRes.banner_sk.includes("25 s"), hrRes.banner_sk);
  assert.ok(hrRes.tooltip_sk.includes("limit 15 s") && !hrRes.tooltip_sk.includes("25 s"), hrRes.tooltip_sk);

  // Boundary 15.01 s -> NEVER emits "15 s > 15 s"
  const b15 = SF.evaluateReactionWindow(15.01, POLICY, { publishMaxAgeSec: 30 });
  assert.equal(b15.zone, "expired");
  assert.equal(b15.badge_sk, "Potvrdenie vypršalo (> 15 s) — nutná nová kontrola");
  assert.ok(!b15.badge_sk.includes("15 s > 15 s") && !b15.banner_sk.includes("15 s > 15 s"));

  // Boundary 10.2 s -> NEVER emits "10 s · spomaľuje sa (> 10 s)"; 10.5 s rounds half-up to "11 s"
  const b10 = SF.evaluateReactionWindow(10.2, POLICY, { publishMaxAgeSec: 30 });
  assert.equal(b10.zone, "elevated");
  assert.equal(b10.badge_sk, "Potvrdené · spomaľuje sa (> 10 s)");
  assert.ok(!b10.banner_sk.includes("pred 10 s"), b10.banner_sk);
  assert.equal(SF.formatAge(10.5), "11 s");
  assert.equal(SF.formatAge(86400), "1 d");
});
