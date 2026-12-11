// Offline testy operator_arb.js (bez DOM/siete).
// Spustenie: node surebet/inspector/redesign/static/operator_arb.test.mjs
// Pokrýva čisté kontrakty: operator gate, presnú A identitu, explain cesty,
// normalizáciu kontroly povýšenia a porovnania A/B. Sieťové akcie (explicitné
// kliky, bez pollingu, bez /api/arb/pending) overuje browser regresia v parentovi.
import assert from "node:assert/strict";
import {
  CAUSE_LABELS_FALLBACK, causeLabel, comparisonModel, explainPath,
  isOperator, oppToken, promoteModel, revalidateChoices,
} from "./operator_arb.js";

const leg = (extra = {}) => ({
  bookmaker: "FortunaSK", source: "prematch", fixture: "f1",
  market_id: "m1", selection_id: "s1", outcome: "home", ...extra,
});
const row = (extra = {}) => ({
  lane: "A", live: false, state: "active", key: "k1", sig: "sig|a",
  active_since: 1000, event: { home: "Dom", away: "Hosť" }, label: "1",
  legs: [leg(), leg({ bookmaker: "NikeSK", fixture: "f2", market_id: "m2", selection_id: "s2", outcome: "away" })],
  ...extra,
});

// 1) operator gate: len presné true
assert.equal(isOperator({ operator: true }), true);
assert.equal(isOperator({}), false);
assert.equal(isOperator(null), false);
assert.equal(isOperator(undefined), false);
assert.equal(isOperator({ operator: "true" }), false);
assert.equal(isOperator({ operator: 1 }), false);

// 2) oppToken: presná identita natívneho A pozorovania; nič iné neprejde
{
  const t = oppToken(row());
  assert.equal(typeof t, "string");
  assert.equal(oppToken(row()), t); // deterministické
  // poradie nôh nerozhoduje (set identita)
  const flipped = row({ legs: [...row().legs].reverse() });
  assert.equal(oppToken(flipped), t);
  const bad = [
    row({ lane: "B" }), row({ live: true }), row({ state: "ended" }),
    row({ key: " k1" }), row({ key: "" }), row({ sig: " " }),
    row({ active_since: 0 }), row({ active_since: NaN }), row({ active_since: "1000" }),
    row({ legs: [leg()] }),
    row({ legs: [leg(), leg({ selection_id: "" })] }),
    row({ legs: [leg(), leg()] }), // duplicitná noha
    row({ legs: [leg(), leg({ bookmaker: "  " })] }),
    null, undefined, {},
  ];
  for (const r of bad) assert.equal(oppToken(r), null, JSON.stringify(r)?.slice(0, 80));
  // každá zmena identity mení token
  assert.notEqual(oppToken(row({ key: "k2" })), t);
  assert.notEqual(oppToken(row({ sig: "sig|b" })), t);
  assert.notEqual(oppToken(row({ active_since: 1001 })), t);
}

// 3) revalidateChoices: len platné A riadky, duplicity kľúčov von, label z eventu/nôh
{
  const good = row();
  const dup = row({ active_since: 2000 }); // rovnaký key
  const choices = revalidateChoices({ opportunities: [good, dup, row({ lane: "B", key: "k3" })] });
  assert.equal(choices.length, 0, "duplicitný kľúč ani B riadok nesmie byť na výber");
  const single = revalidateChoices({ opportunities: [good] });
  assert.equal(single.length, 1);
  assert.equal(single[0].key, "k1");
  assert.equal(single[0].since, 1000);
  assert.ok(single[0].label.includes("Dom") && single[0].label.includes("Hosť"));
  assert.ok(single[0].label.includes("FortunaSK: home"));
  assert.equal(revalidateChoices(null).length, 0);
  assert.equal(revalidateChoices({}).length, 0);
  assert.equal(revalidateChoices({ opportunities: "x" }).length, 0);
}

// 4) explainPath: escapovanie sig aj páru
{
  assert.equal(explainPath("opp", "a|b&c=d"), "/api/arb/explain?kind=opp&sig=a%7Cb%26c%3Dd");
  assert.equal(explainPath("match", ["A:1", "B:2"]), "/api/arb/explain?kind=match&a=A%3A1&b=B%3A2");
  const q = new URLSearchParams(explainPath("opp", "ctx|s").split("?")[1]);
  assert.equal(q.get("kind"), "opp");
  assert.equal(q.get("sig"), "ctx|s");
}

// 5) promoteModel: normalizácia kontroly (GET aj POST check tvar), odmietnutie neplatných
{
  const check = {
    ok: true, reasons: [], revision: 7, production_digest: "prod1234567890", shadow_digest: "shdw1234567890",
    evidence: {
      run: "run1", common_inputs: 25, coverage_b: 0.9,
      labels: { A: { all: { tp: 3 } }, B: { all: { tp: 4 } } },
      opportunities: { both: 1, only_a: 2, only_b: 0 }, matches: { both: 5, only_a: 0, only_b: 1 },
    },
  };
  const m = promoteModel(check);
  assert.equal(m.ok, true);
  assert.equal(m.revision, 7);
  assert.equal(m.productionDigest, "prod1234567890");
  assert.equal(m.evidence.run, "run1");
  assert.equal(m.evidence.commonInputs, 25);
  assert.equal(m.evidence.coverageB, 0.9);
  assert.deepEqual(m.evidence.labelsB, { all: { tp: 4 } });
  assert.deepEqual(m.evidence.opportunities, { both: 1, only_a: 2, only_b: 0 });

  const blocked = promoteModel({ ok: false, reasons: ["porovnanie A/B nie je zapnuté", 42, null], evidence: null });
  assert.equal(blocked.ok, false);
  assert.deepEqual(blocked.reasons, ["porovnanie A/B nie je zapnuté"]);
  assert.equal(blocked.evidence, null);

  for (const bad of [null, undefined, {}, { ok: "yes", reasons: [] }, { ok: true }, { ok: true, reasons: "x" }])
    assert.equal(promoteModel(bad), null, JSON.stringify(bad));
}

// 6) comparisonModel: vnorený tvar state.comparison.comparison; bez behu null
{
  const state = {
    comparison: {
      id: "r1", started: 100, ended: null,
      lanes: { A: { inputs: 10 }, B: { inputs: 9 } },
      comparison: {
        common_inputs: 9,
        opportunities: { both: 1, only_a: 0, only_b: 2 },
        matches: { both: 3, only_a: 1, only_b: 0 },
        per_input: {}, causes: { opps: { min_confidence: 3 } },
        cause_labels: { min_confidence: "prah istoty neovereného páru" },
        items: {
          opps: [{ only: "B", sig: "s", causes: ["min_confidence"] }],
          matches: [{ only: "A", pair: ["a", "b"], causes: ["window_sec"] }],
        },
      },
    },
    profiles: { state: { revision: 1 } }, guard: { paused: null },
  };
  const c = comparisonModel(state);
  assert.equal(c.runId, "r1");
  assert.equal(c.commonInputs, 9);
  assert.deepEqual(c.causes, { opps: { min_confidence: 3 } });
  assert.equal(c.causeLabels.min_confidence, "prah istoty neovereného páru");
  assert.equal(c.items.opps.length, 1);
  assert.equal(c.items.matches[0].pair[0], "a");
  assert.equal(c.profiles.state.revision, 1);

  assert.equal(comparisonModel(null), null);
  assert.equal(comparisonModel({}), null);
  assert.equal(comparisonModel({ comparison: null }), null);
  assert.equal(comparisonModel({ comparison: { id: "x" } }), null);
  // items chýbajú → prázdne polia, nie pád
  const bare = comparisonModel({ comparison: { id: "y", comparison: { common_inputs: 0 } } });
  assert.deepEqual(bare.items, { opps: [], matches: [] });
}

// 7) causeLabel: serverový popis má prednosť, inak fallback z compare.py, inak kód
{
  assert.equal(causeLabel("min_confidence", { min_confidence: "serverový" }), "serverový");
  assert.equal(causeLabel("min_confidence", {}), "prah istoty neovereného páru");
  assert.equal(causeLabel("min_confidence", null), CAUSE_LABELS_FALLBACK.min_confidence);
  assert.equal(causeLabel("nieco_nove", null), "nieco_nove");
  assert.equal(causeLabel("window_sec", { window_sec: "" }), "okno odchýlky výkopu");
  // fallback musí kryť všetky príčiny, ktoré compare.py vracia
  for (const code of ["spelling_tolerance", "diagnostic", "min_confidence", "containment_tiers",
    "anchor_substitution", "orientation_dominance", "witness_veto", "window_sec", "group", "check", "unexplained", "limit"])
    assert.ok(typeof CAUSE_LABELS_FALLBACK[code] === "string" && CAUSE_LABELS_FALLBACK[code], code);
}

console.log("operator_arb.test.mjs OK");
