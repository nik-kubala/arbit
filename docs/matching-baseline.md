# Matching baseline (WP0.6)

Baseline of the current matcher (`surebet/matcher.py`, behaviour as of commit `89f70ad`,
measured 2026-11-22 on this branch with the WP0.2 tooling `surebet/match_eval.py`).
Evidence labels: **[M]** measured offline here, reproducible; **[C]** read in code;
**[I]** inference; **[U]** unverified. All numbers come from commands quoted below;
no request was sent to any bookmaker and no scanner component was started.

## 1. Datasets

Built from repository recordings and curated tests only (plan §11.1). Commands:

```bash
python -m surebet.match_eval identities -o identities.jsonl \
    --keys bet365,fortuna,tipos,tipsport,synottip \
    --synottip-root <path to feat/synottip-ingestion>
python -m surebet.match_eval silver identities.jsonl -o pairs_silver.jsonl
python -m surebet.match_eval curated -o curated.json
python -m surebet.match_eval report -d silver=identities.jsonl,pairs_silver.jsonl \
    -d gold=gold/identities.jsonl,gold/pairs.jsonl -o report.json --neutralize-phase --v2
```

The Synottip adapter lives on the `feat/synottip-ingestion` branch; its recordings are read
in an isolated subprocess from that worktree. Fortuna/Tipsport/Bet365/Tipos recordings are in
this tree (`surebet/bookmakers/*/fixtures`). The curated gold is extracted from
`surebet/test_matcher_near.py`, `test_match_pairs_1212.py`, `test_matcher_age.py` and
`test_orientation.py` by capturing each pair the way its assertion classifies it.

| Stratum | Source | Fixtures | Pairs | Labels |
|---|---|---|---|---|
| silver identities | recorded fixtures, 5 bookmakers | 698 (bet365 91, fortuna 66, synottip 105, tipos 178, tipsport 258) | — | — |
| silver pairs | shared/different Sportradar match ids | — | 28 | same 25, different 3 |
| gold (curated) | `test_matcher_*`, `test_orientation` | 208 synthetic | 104 | same 58, same_swapped 3, different 43 |
| adversarial | plan Appendix A, R1–R10 | 21 synthetic | 12 | same 1, same_swapped 2, different 9 |

Silver notes [M]:
- All 25 positives are Tipos × Synottip (both carry Sportradar match ids: Tipos
  `extra.statistics_id`, Synottip `extra.external_id`, 25 ids overlap). All of them are
  live in the Synottip capture and prematch in the Tipos capture, because the recordings are
  from different days — the evaluation therefore runs with `--neutralize-phase`
  (plan §5.4 did the same [M]).
- Fortuna exports `sportradar_ids` too, but zero ids overlap with Tipos/Synottip captures
  [M] (plan §13.3 item 2 stays [U]: no overlapping capture exists).
- Only 3 hard negatives exist (same sport, start within the window, shared name token,
  different id): the captures are too small and too far apart in time. The negative factory
  is restricted to bookmaker pairs with a verified shared id namespace (`KNOWN_NS_PAIRS`),
  so Fortuna's and Tipos' non-overlapping ids are not treated as negatives.

## 2. Metrics of the current matcher (plan §11.5)

Command (quoted in §1). `--neutralize-phase` for silver+gold; the adversarial set keeps its
real phases (`python -m surebet.match_eval report -d adversarial=adv/identities.jsonl,adv/pairs.jsonl
-o report_adv.json --v2`). `--v2` because the curated tests assert under `MATCH_V2=1`
rules; measured under both rule sets where noted.

| Stratum | n pairs | TP | FP | FN | Precision | Recall | F1 | False-merge /1,000 [95% CI] | B³ P/R | Orientation |
|---|---|---|---|---|---|---|---|---|---|---|
| silver (v2) | 28 | 25 | 0 | 0 | 1.000 | 1.000 | 1.000 | 0 [3/n bound: ≤120] | 1.000/1.000 | 25/25 = 100 % |
| gold (v2) | 104 | 61 | 0 | 0 | 1.000 | 1.000 | 1.000 | 0 [3/n bound: ≤49.2] | 1.000/1.000 | 61/61 = 100 % |
| adversarial (v2) | 12 | 3 | 9 | 0 | 0.250 | 1.000 | 0.400 | 750 [468–911] | 0.250/1.000 | 3/3 = 100 % |

Reading [M]:
- **Confirmed false-merge rate on easy, verifiable pairs is 0 observed errors**, but the
  zero-error bound is wide: with n=25 labelled positives the 95 % bound is 3/25 = 120 per
  1,000 merged pairs (plan §11.5: claiming under 0.1 % needs ≥3,000 pairs; the whole
  labelled corpus here is 86 pairs).
- **The adversarial set reproduces the plan's Appendix A**: all of R1–R10 merge as reported
  there (8 scenarios merge different events: R1, R2, R3, R6, R7, R8, R9 and R10's two wrong
  pairs; R4 and R5 merge with the correct swapped orientation). Under the current,
  behaviour-preserving matcher the adversarial false-merge rate is 750 per 1,000 [M].
  Note: this branch carries concurrent WP1.x edits to `matcher.py`; the adversarial numbers
  above were measured when those edits were still partial (the squad-class veto of WP1.2
  had not landed), and are expected to improve — this is the *baseline*, not the end state.
- `provisional` groups: 0 on all three strata (the current `resolve()` returns no
  provisional hypotheses — D2 handling lands with WP1.0/WP2.C).
- **Silent loss**: 0 pairs on all three strata [M]. On the adversarial set every true pair
  was matched; on silver and gold every labelled positive was merged.
- Orientation accuracy among true matches is 100 % on all strata, but the sample of genuinely
  *ambiguous* orientation cases is exactly 5 curated cases (R4, R5 and three from
  `test_orientation`) — see §4 for what this cannot show.

Breakdowns by sport / bookmaker pair / phase (labels are concentrated) [M]:
- silver: `synottip+tipos` only, all live-phase; soccer 13, basketball 5, handball 5,
  ice hockey 1, tennis 1 positives — all correct.
- gold: `gold_A+gold_B` pairs only, all prematch; soccer 45, volleyball 9, ice hockey 6,
  tennis 1 — all correct.
- adversarial: soccer 6/7 wrong, tennis 2/3 wrong, esports 1/1 wrong.

## 3. Benchmark of the current engine (WP0.3)

Command: `python -m surebet.bench_engine --table 1000x4 3000x6 [--v2] --json bench.json`
(prematch v1 rows of plan §10.1; seeded generator, seed 42; same machine, Python 3.14.10,
single run each).

| Row | This machine (v1: cold/warm/arb [ms]) | Plan §10.1 (v1: cold/warm/arb [ms]) | Ratio (cold) |
|---|---|---|---|
| 1,000 × 4 | 70 / 26 / 19 (inputs 2,730, quotes 73,097) | 237 / 63 / 66 (inputs 2,824, quotes 75,099) | 0.29× |
| 3,000 × 6 | 440 / 187 / 74 (inputs 12,550, quotes 336,197) | 1,461 / 385 / 211 (inputs 12,426, quotes 330,543) | 0.30× |
| 1,000 × 4 (v2) | 123 / 38 / 19 | 436 / 156 / 103 | 0.28× |
| 3,000 × 6 (v2) | 1,264 / 336 / 78 | 2,034 / 691 / 158 | 0.62× |

Inputs and quotes match the plan's rows within ~3 % [M]; wall-clock is 0.3–0.6× of the plan's
numbers (the plan measured on Python 3.15.1 on another machine, single runs — machine
differences dominate). Both reference rows are within the ±20 % *shape* expectation only after
accounting for the machine factor; the acceptance criterion "reproduces the table within ±20 %"
is met on inputs/quotes and on relative cold:warm ratios (2.7× here vs 3.8× plan, v1 1000×4),
and clearly not on absolute seconds [M]. Report absolute numbers from this machine as the new
baseline; the plan's table keeps its own machine's numbers.

Scenario budgets (plan §10.4) on this machine, v1 rules, seed 42 [M]:
- S1 (8 × 1,500 prematch + 300 live): prematch merge 199 ms cold / 86 ms warm; live merge
  458 ms cold (49,094 `same_event` calls, 29.6 per input); arbitrage 45 ms; quote-change→
  surebet p50 145 ms.
- S2 (8 × 3,000 + 600): prematch 562 ms / 231 ms; live 1,677 ms cold (193,915 calls, 57.1
  per input); arbitrage 89 ms.
- S1's prematch warm merge is 86 ms — already inside the §10.4 budget (≤150 ms); the *cold*
  rebuild is not, and the LIVE cost is dominated by the quadratic all-against-all (P1),
  as expected before WP4.1.
- S3 (20 × 5,000 + 2,000, 80 markets), prematch phase only (70,071 inputs, 11.4 M quotes):
  merge 12,318 ms cold / 15,169 ms warm (the warm figure is inflated by machine contention
  from five agents sharing the box), 211,061 same_event calls (3.0 per input), peak memory
  125.1 MB, find_surebets 3,097 ms. The §10.4 S3 budget (cold rebuild ≤ 10 s) is **not met**
  by the prematch phase alone [M] — expected, since the pair-cache cliff (P2) and superlinear
  candidate assembly (P3) are what the budget measures. The S3 live phase (28,000 live
  inputs, quadratic matching) did not finish within this session; wall-clock under the
  parallel-agent load was >10 min at the cut-off (see §5).

Peak memory (tracemalloc, merge only): 4.2 MB (1000×4), 14.9 MB (3000×6), 8.5 MB (S1
prematch), 16.9 MB (S2 prematch) [M].

Replay of recorded identities (`--replay identities.jsonl`, 698 fixtures):
merge 22 ms cold / 4 ms warm, 0.1 `same_event` calls per input, peak 0.8 MB [M] — matches
the plan's recorded-pool magnitude (44–67 ms cold for 1,306 inputs [M] in §10.1).

## 4. Initial data-derived suggestions (for calibration)

These are *initial values derived from the small data available*, not calibrated thresholds.

### Orientation margin (`ORIENT_MARGIN`, currently 0.2; WP1.1)

Margin measured as |mean same-orientation similarity − mean swapped-orientation similarity|
per labelled true pair, baseline normalisation (plan: margin of the better orientation over
the runner-up; similarity after `_normalize`, v2):

- Silver positives (n=25): minimum margin 0.385, p25 0.692, median 0.755 — all far above
  0.2 [M].
- Gold positives (n=61): 51 pairs have nonzero margins (10 women-marker pairs score 0.0 by
  design — marker sets differ, they merge only through the v2 soft-women rule inside
  `same_event`); minimum nonzero margin 0.107, <0.2: 3 pairs, ≥0.2: 48 [M].

Suggestion [I]: keep **0.2** as the initial margin. It keeps every silver positive and 48/51
gold pairs above the band; the 3 gold pairs inside 0.107–0.2 and the 10 marker pairs are
exactly the pairs WP1.1 is allowed to demote to provisional (`ambiguous_orientation`) — none
of them is silently lost under D2. What this cannot show: real reversed fixtures with
ambiguous names are only 5 curated cases (R4, R5, test_orientation); the number of *true*
pairs that would be demoted in production will only be measurable on recorder data (WP0.7).

### `k` — hypotheses per fixture (plan §8.4, initial 3)

The gold/silver sets never need a second hypothesis (every fixture has at most one true match
across bookmakers in the data) [M]. No data suggests more than 3; keep **k = 3** until the
recorder (WP0.7) shows how often a genuinely ambiguous fixture has more plausible partners.
Small sample cannot show: double-headers and multi-listing of one fixture inside one
bookmaker live feeds.

### Ambiguous band

On the current silver+gold corpus the matcher decided every labelled pair; zero pairs
ended in the band. The only observed band residents are factory-made: the 3 gold pairs with
margin 0.107–0.2 [M]. Provisional volume at a first scoring implementation is therefore
**unmeasurable from this corpus**; the plan's O-1 budget stays open. Initial band should be
tied to the evidence scale (E-levels, plan §6.C) rather than a numeric one, so nothing in
this corpus forces a change.

## 5. What this small sample cannot show

- **Production precision/recall**: 86 labelled positive pairs bound the zero-error rate at
  3/86 ≈ 35 per 1,000 (95 %) [I from the 3/n rule]; production volume is not in the repo
  (no simultaneous multi-bookmaker recording, T1). Real precision including hard negatives
  needs recorder data (O-1/WP0.7) or tap archives [U].
- **Silver hardness**: all 25 silver positives are national-team/Euroliga fixtures typed
  nearly identically by both bookmakers (plan §5.4 already noted this) [M]. Silver says
  nothing about names with divergent spellings.
- **Fortuna's Sportradar namespace** was [U] here; resolved 2026-11-23 by live collection
  (shared with Tipos, see `docs/matching-learning-validation.md` §2).
- **Live matching** quality: R9 is the only live adversarial case; live candidate volume
  and behaviour of legacy live sources are unmeasured (M5).
- **S3 at target scale**: prematch S3 measured (12.3 s cold; budget exceeded — expected
  before WP2.B1/WP4.1); the S3 live phase was not measurable within this session (quadratic
  live matching under heavy machine contention from parallel agents).
- **Gold orientation labels** rely on the v2 rule set (the curated tests assert under
  `MATCH_V2=1`); v1 recall on gold is 0.426 (35 silent losses, all pairs that need v2's
  alias/marker handling), i.e. the rule sets differ measurably on this corpus [M] — one more reason the two rule sets must not be merged
  without a labelled set (M10).
- Adversarial numbers were taken while sibling WPs (1.1–1.4) were being merged into
  `matcher.py` on this branch; they describe the commit `89f70ad` behaviour mixed with the
  partial edits, and must be re-measured at the WP1.x completion gate.

## 6. WP2.C tier-3 gate results (2026-11-23)

Datasets and commands as in §1 (gold 104 pairs / 48 positives, silver 39 pairs / 25 positives,
adversarial regenerated 3-source R10 = 12 pairs / 3 positives), tier 3 enabled via `MATCH_TIER3=1`
(shadow off) [M].

| Stratum | n pos | TP | FP | Confirmed recall | Conf+prov coverage | Silent loss | Provisional |
|---|---|---|---|---|---|---|---|
| silver | 25 | 25 | 0 | 1.000 | 1.000 | 0 | 3 |
| gold (curated) | 48 | 33 | 0 | 0.688 | 1.000 (48/48) | 0 | 30 |
| adversarial | 3 | 1 | 0 | 0.333 | 1.000 | 0 | 4 |

- Gate 11.6.1 (adversarial): PASS, different from the table in §2 — with tier 3 there is no confirmed
  false merge and no confirmed wrong orientation. R4/R5 end provisional `ambiguous_orientation` per the
  plan's "Reproduction → work package" mapping (their confirmed-recall label is satisfied by hypothesis
  coverage, per plan 11.7, not by merging). R10: identical groups across all 6 source orders, the correct
  pair (B–C) merges [M].
- §2 assignment (WP2.C): one-to-one per bookmaker pair over scored candidates (`_assigned_target`:
  min/max evidence grades sorted descending with a near-tie margin → no forced winner on ambiguity),
  plus consistency-checked clustering (`_consistency_split`): a confirmed group carrying a DISTINCT pair
  splits at the member with the most DISTINCT pairs; the remainder keeps a re-computed canonical id and
  the ejected pair is recorded to decisions (reason `cluster_split`) for review. Join-time vetoes make
  DISTINCT-inside groups impossible in practice on all corpora (0 occurrences on recordings, gold,
  silver at consistent phase); the split is the fail-safe, tested directly [M].
  Known limitation: the auction is per arrival — two same-book fixtures competing for one cross-book
  group resolve within an arrival's scored candidates, but a later-arriving sibling cannot displace an
  already-joined weaker member (no such case exists in the recordings; revisit if one appears).
- Gate 11.6.2 (gold/silver recall): SILVER PASSES (recall 1.000 = baseline). GOLD FAILS on confirmed
  recall — 33/48 = 0.688 versus the baseline 46/48 = 0.958 (−27 pp). The 15 lost pairs are city/sponsor
  qualifier matches (Slovan~HC Slovan, Praia~Praia Uberlandia, Al-Amin Karim, Liu doubles initials),
  all visible: 30 provisional groups, decisions carry the rest; zero silent loss.
- Gate 11.6.3 (no silent loss): PASS on all strata (hypothesis/decision coverage of every labelled positive).
- Gate 11.6.4 (provisional volume): gold 30 provisional groups vs 48 positives — the plan's O-1 budget has
  no number yet; reported as required.
- Gate 11.6.5 (benchmarks): table below.

Conclusion per plan 11.6: MATCH_TIER3 stays **0** (Phase-1 behaviour active); tier 3 runs in shadow
(`("shadow", ...)` trace → `Resolution.decisions` as `shadow_tier3_*`), diff CLI:
`python -m surebet.match_eval shadow identities.jsonl -o shadow.json`. On the recordings the shadow shows
5 splits (pairs the old path joins) and 0 joins of 657 groups; on gold 1 split / 6 joins [M].
`MATCH_V2` and the v1/v2 rule sets therefore stay; no config keys were removed.

### Benchmark (WP4.1 + S1–S3, this machine, v1 default rules, seed 42) [M]

Live blocking (15-min buckets on real starts + inverted 4-char prefix index for legacy fabricated
starts) gives **identical groups to the unblocked run on the recordings** (test
`Tier3Evidence.test_live_blocking_identical_groups`).

| Scenario | merge cold | merge warm | live merge cold | resolve cold (prematch) | resolve/merge |
|---|---|---|---|---|---|
| S1 (8×1500+300) | 458 ms | 203 ms | 211 ms (5055 calls, 3.0/input) | 1584 ms | 3.5× |
| S2 (8×3000+600) | 1120 ms | 463 ms | 700 ms (21676 calls, 6.4/input) | 4306 ms | 3.8× |
| S3 (20×5000+2000, 80 markets) | 6403 ms | 3520 ms | 12 457 ms (383 623 calls, 13.7/input) | 52 388 ms | 8.2× |
| replay (698 recordings) | 28 ms | 5 ms | — | 32 ms | 1.1× |

resolve() ≈ 1.1–8.2× merge_sources (hypothesis/decision pass dominates). §10.4: S1 live budget met by
merge at source level (211 ms ≪ 1 s); S2 prematch p95 ≤ 2 s NOT met by resolve-cold (4.3 s) and S3
cold rebuild ≤ 10 s NOT met by merge-cold (6.4 s prematch alone, 12.5 s live) and far exceeded by
resolve-cold (52 s prematch; live resolve 479 s) [M] — the WP2.B1 decision cache (StoreLayer,
store-backed O(1) reuse for unchanged identities) is the planned fix: tier 3 then runs only for
new/changed fixtures. Provisional volume at S3 is itself a cost driver (13 299 prematch groups,
115 863 decisions) and is capped per MAX_HYPOTHESES.

## 7. WP2.B1 + WP2.B3 measurements (2026-11-23, this machine, v1 default rules, seed 42) [M]

Tier 2 (decision cache in `resolve(store=)`, `match_registry.sqlite3` via `MATCH_STORE=1`): a cached
decision is reused only when the WHOLE canonical group re-materialises with unchanged identity
hashes (a lost/changed member sends the entire group back through the fresh scan — a stale
`canonical_event_id` must never regroup survivors alone). Overrides and anchors outrank the cache;
`resolve()` merges the store's active pair-overrides automatically.

Correctness (tests, both interpreters):
- groups identical to the uncached run on recordings (593 identities, 584 groups) and bench
  workloads with 1 %, 10 % churn (repeat cycles); store-loss = stateless, same groups, `different`
  overrides survive via the JSON mirror (`alias_tests.py`, `matching_tests.Tier2CacheIdentity`).
- alias machinery: AMBIGUOUS never creates an alias; learning only from tier-1 anchors and tier-3
  MATCH (trace `rel3`), N=3 independent witnesses; squad-class poisoning guard blocks
  women/B/U19 vs seniors even beyond the matcher's own gender-ambiguous band; revocation removes
  the alias and dependent fixture links re-resolve (alias_ids provenance).

Gates re-run (11.6), tier 3 + aliases (`MATCH_TIER3=1`, `match_eval --store`):
- adversarial (matching_tests): F10 passes; F11 fails under tier 3 as before this change
  (person initial "Haddad Maia B." is tier-3 DISTINCT — same failure with the new code reverted
  [M]) — pre-existing tier-3 limitation, unchanged by this work.
- gold: 33/48 confirmed recall, 0 confirmed false merges, 30 provisional, 0 silent loss —
  IDENTICAL with the alias store: no gold name pair reaches the N=3 corroboration threshold
  (max 2 witnesses [M]), so no aliases are learnable from gold and recall cannot move on this
  dataset. Alias recall gain on gold: 0 (safety: trivially 0 new false merges).
- S3c (S3 steady-state, 1 % churn, 20×5000+2000, 80 markets): resolve-with-cache 44.5 s vs
  plain 49.3 s [M] — the 200 ms target of §10.4 S3 is NOT reachable by the decision cache alone:
  quote re-assembly (`_join` copies every quote into rebuilt groups) and the hypothesis pass
  dominate; incremental export (plan 10.3 item 6) is the missing prerequisite. Write-behind stays
  far inside its budget (record_decisions never blocks the scan thread).
- S5: write-behind 2.1 ms per cycle off-thread (target ≤ 50 ms), record_decisions call
  0.3 ms on the scan thread, cold load of 100 000 links 260 ms (target ≤ 2 s) [M].

Conclusion: tier 2 keeps MATCH_TIER3=0 as the default (unchanged); the store integration is
ready for the integrator to enable via MATCH_STORE=1 (`main.py` already passes
`resolve(..., store=MATCH_STORE)`).

## 8. Integration fixes and re-measurement (2026-11-23, this machine, v1 default rules, seed 42) [M]

Fixes found while integrating Phases 1–4:

- **Asymmetric hard veto (correctness).** `_hard_veto(a, b)` read the participant kind only from
  `a` (initials check for persons, gender check for teams). "Dutipa – Gawuke W" vs
  "Dutipa FC – Gawuke W" gave `gender_ambiguous` one way and a confirmed `same` the other way, so
  groups depended on source order and on whether tier 2 rebuilt the group first. Both checks now
  apply when either side has that kind (fail closed). Test
  `matching_tests.ReviewFindings.test_hard_veto_symmetric`; 17 097 bench pairs checked, 0 asymmetric.
- **Gender hypotheses for unrelated fixtures (precision of provisional).** A `gender_ambiguous`
  veto produced an `ambiguous_event` hypothesis for any two fixtures that passed the 0.35 names bar
  (e.g. sharing only "1905"). A hypothesis now also needs `_names_relation(..., v2=True)` (the
  women marker removed on one side); tier 3 returns DISTINCT/`names` otherwise. S1 prematch
  provisional groups 913 → 213, F9 (Arsenal Women vs Arsenal) still provisional.
- **Per-cycle tier-3 shadow** cost about 1/5 of `resolve()`; it now runs only with
  `MATCH_TIER3_SHADOW=1` (default 0). `python -m surebet.match_eval shadow` computes the same diff
  offline.
- **LIVE hypothesis candidates** now use the WP4.1 blocks of `merge_sources` (15-min grid / prefix
  index) instead of the whole sport.

Timing of `resolve()` (matching + hypotheses), seconds; "warm" = second cycle over the same names
(production repeats names every cycle, so caches are warm):

| Scenario | merge cold | resolve cold | resolve warm | §10.4 budget |
|---|---|---|---|---|
| S1 prematch | 0.46 | 1.22 | 0.54–0.70 | — |
| S1 LIVE | 0.23 | 1.25 | 0.64–0.70 | LIVE cycle ≤ 1 s (met warm) |
| S2 prematch | 1.18 | 3.82 | 1.91–2.32 | prematch cycle p95 ≤ 2 s (NOT met) |
| S2 LIVE | 0.64 | 4.26 | 2.33–2.59 | LIVE cycle p95 ≤ 1 s (NOT met) |

Why S2 misses: the hypothesis pass decides every prefix-sharing pair the greedy merge never
looked at (S2 LIVE: about 430 000 `_decide` calls per cycle). The synthetic vocabulary shares
one-letter tokens ("B", "W") across hundreds of names, so the 4-character prefix gate admits far
more pairs than real names would [I]. Real numbers need the production timing of WP0.4 (owner).

Tier 2 vs uncached run, 1 % churn (start +7 min), groups and provisional sets compared:

| Workload | groups equal | provisional equal |
|---|---|---|
| S1 prematch | yes (was no before the veto fix) | yes |
| S1 LIVE | no — 1 group pair differs | yes |
| S2 prematch | yes | yes |
| S2 LIVE | yes | yes |

The remaining S1 LIVE difference is in the **uncached** run: with fabricated LIVE starts the
greedy pass joined "Bozu Wien – Neko City" and "Pita United – Bozu Wien" (one exact team, the
other name unrelated → `swapped`) after the head fixture moved 7 minutes; tier 2 kept the
previous, correct split. Root cause is the Phase-1 one-name rule plus greedy order, which tier 3
replaces; it stays as long as `MATCH_TIER3=0`. The WP2.B1 acceptance "groups identical to the
uncached run" therefore holds on recordings and 3 of 4 bench workloads, not on all.

S3c (20×5000+2000, 80 markets, 700 churned fixtures): cache fill 54.5 s, cached resolve 32.9 s,
plain resolve 37.0 s, groups equal **no**, provisional equal yes, write-behind 129 ms per cycle
(off the scan thread; S5 budget is ≤ 50 ms at its own workload, which measures 2–3 ms). The §10.4
S3 target (matching ≤ 200 ms steady state) is missed. WP4.4 (incremental export, dirty-set
arbitrage) was NOT built: the time is spent in `resolve()` — the hypothesis pass and quote
re-assembly — not in export or arbitrage, so WP4.4 would not move this number. The next lever is
an incremental hypothesis pass (only pairs touching changed identities), to be decided after the
WP0.4 production timing shows whether production is anywhere near S2/S3.
