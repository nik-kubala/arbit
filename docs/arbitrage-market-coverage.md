# Arbitrage market coverage

Branch `feat/arbitrage-market-coverage`, based on `integration/fortuna-tipos-dashboard` (50ee906), which
contains `f57c533` (matching/learning validation) plus the native Fortuna/Tipos adapters. `origin/main`
(e639e03) is the merge base of all ingestion branches and has no newer arbitrage engine. `MATCH_TIER3`
stays disabled; matching code is unchanged.

## Where collected odds were lost

Pipeline: adapter `Market` → `Semantics` (adapter mapping, evidence) → `ingestion/semantics.engine_market`
(scanner key) → `bridge.export` → `arbitrage.find_surebets`.

1. **Adapter left the market unclassified** (`semantics=None`): period/half/set markets, European
   handicaps, team totals outside soccer, tennis games, basketball points. Largest loss.
2. **Engine allowlist rejected classified meanings**: per-sport `RULES` table knew a handful of
   (family, period, scope, unit) combinations; every whole or quarter line (`2.0`, `2.25`) was rejected
   because the per-key formula cannot price a push; totals above 10 were rejected by `half_line`.
3. **Calculation only knew** `h2h` / `totals_x.5` / `ah_x.5` / `btts` (+ the cross combinations).

Not addressed here (fixture level): Bet365 live records without participants, unmapped sports.

## Key grammar (`surebet/markets.py`)

`[side_][period_|rt_|sets_][unit_]family`. Periods `1h_ 2h_ q1_–q4_ p1_–p3_ set1_–set7_ map1_–map5_`
(a segment never includes overtime), `rt_` = whole match in regulation for sports with overtime, units
`pts_` / `games_` (no unit = goals, `sets_` = sets of the whole match), families `h2h dc dnb btts
totals_<line> ah_<home line> eh_<home line> range margin`. Every legacy key keeps its exact string (sent.json, history
and dedupe depend on it); `format(parse(k)) == k` for all of them. `swapped_key` swaps sides and negates
`ah`/`eh` lines; `swapped_outcome` swaps `home/away`, `1X/X2` and negates `margin` intervals.

`range` (count axis, optional team side) and `margin` (home − away) are interval families: one market key,
every outcome is an integer interval `"lo:hi"` with open bounds (`"5:"`, `":-3"`, `"0:0"`), built by
`markets.interval_role`. A bookmaker's "other" / "iný" bucket has no role (collected, never priced).
Several native markets may share one interval key only when their outcome sets are disjoint
(`bridge._rows`), otherwise all of them are dropped as `duplicate_key`.

`x:<part>&<part>…` is a pre-built combination market (contract family `combo`): the product of 1X2 with
a draw, half-line totals and BTTS parts, each part itself a key the engine accepts for that sport
(`x:h2h&totals_2.5`, `x:1h_h2h&h2h`, `x:totals_2.5&btts`, `x:h2h_regtime&rt_totals_5.5`). Parts are in
canonical order (winner, totals, BTTS; segments before the whole match) so one meaning has one key.
Outcomes join the part roles with `+` (`home+over`, `draw+away` = half-time draw, full-time away).
`swapped_outcome` swaps every `home`/`away` token. A combo is a single bookmaker market, not a BetBuilder,
so BetBuilder component-void rules do not apply.

## What the engine accepts (`surebet/ingestion/semantics.py`)

`SPORTS[sport] = Sport(periods, units, overtime, draw)` replaces the old table:

| sport | segments | units | overtime | draw |
|---|---|---|---|---|
| soccer | half1 half2 | goals | – | yes |
| icehockey | period1–3 | goals | yes | yes |
| basketball | half1 half2 quarter1–4 | points | yes | yes |
| handball | half1 half2 | goals | yes | yes |
| tennis | set1–5 | sets games | – | – |
| tabletennis | set1–7 | sets points | – | – |
| volleyball | set1–5 | sets points | – | – |
| esports | – | – | – | – |

Rules: draw sports need scope `regulation` (only the whole match of an overtime sport may be `overtime`);
other sports `not_applicable`. A winner is 3-way exactly when the segment can end level, otherwise 2-way.
European handicap (`HANDICAP` way 3) needs a drawable segment and an integer line. Team totals (`side`)
are allowed in every sport. Double chance / draw-no-bet are regulation of the whole match or of a segment
(`dc`, `dnb`, `p1_dnb`, `1h_dc`) in every draw sport; an overtime-scoped DC/DNB is rejected. `range` /
`margin` need a regulation scope, except basketball where the overtime-inclusive margin (`pts_margin`) is
allowed. BTTS only soccer and hockey. Lines must be finite multiples of 0.25 (limits: goals 100, points 400,
games 80, sets 7).

## Calculation (`surebet/arbitrage.py`)

* `required_outcomes`: 1X2 of any drawable segment is always 3-way; `eh_` is 3-way; totals and Asian
  handicaps are evaluated per key only for `.5` lines; a combo needs every logically possible outcome of
  its parts (`markets.combo_outcomes` enumerates goal scores, so e.g. a half-time/full-time × total market
  with 14 of 18 product outcomes is complete when the 4 missing ones are impossible; point and set combos
  need the full product). Every recorded Tipos and Fortuna combo offers exactly the possible outcomes.
  `_best_mixed` (one book best everywhere) swaps exactly the one outcome whose next-family quote costs
  least – exact and linear, also for 18-way combos; `calc_stakes` keeps cent stakes above 10 legs.
* `_line_pairs`: within one dimension (same sport, segment, scope, unit, side; family totals or ah) it
  pairs the upper leg (over / home) of one line with the lower leg (under / away) of another, from two
  different book families, when every integer final state is a **full win** of at least one leg
  (`full_win`). Quarter lines are split into the two half stakes; a push or half win counts as zero
  payout. With equal-return stakes, every state then pays at least the target return, so the profit from
  `calc_stakes` is a lower bound under both the Asian and the European whole-line convention. The market
  string is `"<upper key>~<lower key>"`; `markets.leg_key` resolves each leg, so revalidation, tracker,
  inspector, notifier and settlement keep working. Same-line whole/quarter pairs are never formed (they
  rely on the refund itself).
* `_axis_covers`: one generic interval engine per dimension (`axis_dim`: count or margin axis, segment,
  unit, side). Each leg is the integer interval where it is a **full win** (`leg_interval`: totals / ah via
  `full_win`, `range` / `margin` buckets, `eh` integer line, regulation 1X2, DNB, DC). A dynamic program
  finds the cheapest chain of at most `MAX_LEGS = 4` legs from at least two book families that covers the
  whole axis (count from 0, margin over all integers) with unique outcome names. Single-market partitions
  and same-family two-line pairs stay with the older passes. Soccer 1X2 and DC never enter (product decision
  6608ac0: football result is sent only as 1 / X / 2). Equal-return stakes give the same lower-bound
  guarantee as `_line_pairs`. Market string `"key=outcome~key=outcome…"` (highest interval first);
  `markets.leg_key` resolves each leg, `settlement.market_families` returns one family per leg.
* Settlement risks (`settlement.risk_lines`): retirement / non-start / minimum duration now apply to every
  tennis and table-tennis market (games and set markets included).

## Bookmaker settlement rules (`surebet/settlement_rules.py`)

Every opportunity gets `basis` (`strict` / `conditional` / `unknown`) and `assumptions`. They are computed
in `arbitrage._finish` from the official Slovak game plans kept in `RULEBOOKS`:

| book | game plan | approved | effective | source |
|---|---|---|---|---|
| Fortuna | ÚRHH 000884/2025 | 2025-12-23 | 2026-01-03 | api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6 |
| Tipos | 000350/2026 + amendment 1 000632/2026 | 2026-05-08 / 2026-09-03 | 2026-05-11 / 2026-09-08 | tipos.sk … herne-plany/kurzove-stavky |

Narrow, evidence-backed exceptions (never blanket bans):

* **Tipos Asian handicap (T1 11/8/d).** The home-side clauses conflict (rule 1: Δ+H ≥ +0.5 wins, rule 2:
  Δ+H = +0.5 wins at (1+o)/2) and Δ+H = +0.25 has no home rule. `tipos_ah` settles the literal text
  (gap = 0); `worst_profit` enumerates every integer state. If the opportunity fails literally but holds
  when rule 2 is read as +0.25, it carries the payoff assumption `tipos_ah_half` → PROVISIONAL; if it fails
  even then → INVALID `settlement_payoff`. Away legs are unambiguous. Points/games/sets AH add the event
  assumption `tipos_ah_units` (11/8/d says these are settled "primerane", details only in the web shop).
* **Bet365** is not on the ÚRHH list of licensed Slovak websites (list of 14.01.2026), so
  `REFERENCE_ONLY_BOOKS` (default `bet365`) makes every opportunity with a Bet365 leg PROVISIONAL
  (`reference_only`); `REFERENCE_ONLY_BOOKS=` restores the old behaviour. Live Asian/European handicap
  (settled from the score at bet time) and live basketball 4th quarter / 2nd half (overtime included) are
  INVALID `settlement_incompatible`. Hockey overtime-scoped match markets carry `bet365_regulation_only`
  (Bet365 settles listed "Regulation Only" competitions at regulation; the list is not in the repository).
* **Event-level assumptions** (mark `conditional`, do not demote): different postponement / interruption
  windows (Fortuna next-day midnight, 13.1.f, 14.1, 14.2; Tipos two calendar days, 14/9, 14/10) →
  `postponement_window`; Fortuna tennis/table tennis retirement is self-contradictory (13.1.a void vs 14.6
  loss, Tipos 14/16/c void) → `fortuna_retirement`. A leg from a book without a rulebook → `unknown`.
* Early-payout promotions (Fortuna "Safebet", Tipos 14/20) only add winning states, so they cannot break a
  full-win lower bound.

### Research inputs reconciled (2026-11-24)

* `surebet-settlement-research-2026-11-23 (1).zip`: variant evidence 39 `VERIFIED_SPECIFIC`, 1 `CONFLICT`
  (Tipos AH), 1 partial; family matrix 240 of 304 rows `UNKNOWN`; cross-book matrix 16 conditional,
  13 incompatible, 5 unknown, **0 compatible**. Claims of "135 verified / 62 compatible" are not supported
  by the archive. The separate audit markdown was not available to this work.
* Confirmed against the official texts: Tipos 11/8/d conflict, Tipos 14/16/c retirement void, Tipos
  14/16/o starter-only soccer player bets (amendment of 08.09.2026), Tipos 14/16/q BetBuilder (a 1.00 leg
  with all others winning returns the stake), Tipos cards 11/8/l, corners 14/7, Fortuna 14.15 tie-break,
  postponement windows.
* Corrected: "Fortuna tennis retirement = loss (14.6)" – 13.1.a voids retirement in tennis, table tennis,
  badminton and beach volleyball, so Fortuna's own plan is contradictory; "all Tipos half/quarter AH
  blocked" – only the home leg at Δ+H = +0.5 / +0.25 is ambiguous, quarter lines are safe under the
  full-win model. Bet365 "Regulation Only" competitions: no row in the archive; only a secondary summary
  of the Bet365 hockey rules, hence an assumption, not a rule.

## Tests

* `surebet/market_coverage_tests.py`: independent settlement model (Asian refunds and strict zero-refund)
  checks every found opportunity in every final state; false-positive catalogue (same whole/quarter line,
  gaps, half vs match, regulation vs OT, team vs match, set vs match, ah vs eh, same book family, soccer
  1X2/DC with margin, buckets without tail, DNB draw refund); random line ladders compared with a
  brute-force pair search; random axis covers on both axes; combos settled independently on every
  half-time/full-time score up to 3 goals per team and half, plus incomplete product, other line, half vs
  match, plain markets mixed with combos and same-family books as negatives; `_best_mixed` against brute
  force.
* `surebet/settlement_rules_tests.py`: Tipos 11/8/d literal settlement table, Tipos AH demotion, Bet365
  live exceptions and reference-only mode, event assumptions.
* `surebet/ingestion/tests.py`, `surebet/market_key_tests.py`, `surebet/label_tests.py`: codec round trip,
  accepted/rejected semantics, labels of new key shapes.
* Adapter packages: positive and mutation tests for every new mapping rule.

## Measured coverage (recorded fixtures)

Same offline data before and after: every `tests.recorded()` capture of the Fortuna, Tipos, Tipsport and
Bet365 packages run through `OddsStore` and `bridge.describe/export`. Counts are role-carrying selections.
"Evaluable" = the selection's key has every outcome `required_outcomes` needs in the same export, or it is a
totals/Asian-handicap line with both sides offered (input of `_line_pairs`). The captures of different books
are different events, so cross-book pairs and opportunity counts cannot be measured offline.

| stage | before (50ee906) | after |
|---|---|---|
| collected | 65 846 | 65 846 |
| fixture usable (participants, start, mapped sport) | 61 254 | 61 254 |
| classified (adapter semantics) | 5 036 | 13 751 |
| scanner key (engine accepts) | 4 088 | 13 748 |
| exported (offered, fresh) | 4 010 | 13 625 |
| evaluable | 3 932 (6.0 %) | 13 544 (20.6 %) |

| book | evaluable before | evaluable after |
|---|---|---|
| Fortuna | 786 | 1 298 |
| Tipos | 2 740 | 11 412 |
| Tipsport | 403 | 831 |
| Bet365 | 3 | 3 |

Engine changes alone (baseline adapters): 3 932 → 4 871 (whole/quarter lines, totals above 10). After:
7 916 half-line, 3 213 line-less and 2 415 whole/quarter-line selections (the last only through
`_line_pairs`). Distinct key stems 17 → 86. Gains by group (overlapping): points markets in basketball,
volleyball, table tennis +3 219; half-time/second-half goal markets +2 103; European handicap +1 107; set
markets +1 096; whole-match totals/AH incl. whole and quarter lines +1 004; tennis games +766; hockey
periods +635; hockey team totals in regulation +616.
Still lost: 47 503 selections unclassified (player props/cards ≈ 22 300, correct score/ranges/margins
≈ 6 800, combos ≈ 4 300, DNB/DC of segments and OT ≈ 2 000, corners ≈ 820, first/next goal ≈ 400), 4 592 in
unusable fixtures (outrights without participants, darts/e-football/snooker/baseball unmapped, Bet365
in-play without participants).

### Second pass (settlement research, 7bdd292 → working tree)

Same script, same captures; evaluability now also counts a leg of an `_axis_covers` chain (a key whose
left and right complements are covered by other keys of its dimension) and combo partitions.

| stage | 7bdd292 | intervals, DNB/DC | + combos (final) |
|---|---|---|---|
| collected | 65 846 | 65 846 | 65 846 |
| classified | 13 751 | 16 299 | 20 039 |
| scanner key | 13 748 | 16 299 | 20 039 |
| exported | 13 625 | 16 175 | 19 907 |
| evaluable | 13 544 (20.6 %) | 15 999 (24.3 %) | 19 715 (29.9 %) |

Per book evaluable 7bdd292 → final: Fortuna 1 298 → 1 625, Tipos 11 412 → 17 253, Tipsport 831 → 834
(handball DC), Bet365 3 → 3. Per sport: soccer 4 518 → 9 178, hockey 2 940 → 3 646, basketball 2 748 →
3 140, handball 718 → 1 131; tennis, table tennis, volleyball, esports unchanged. Sports and competitions
with evaluable odds unchanged (depth, not breadth).

Cross-book combinations cannot be observed in the captures (0 of 248 Sportradar references shared). A
synthetic probe clones each recorded event, quotes the clone at another book (Tipos ↔ Fortuna, Tipsport and
Bet365 → Tipos) with prices × 1.30 and runs `classify_opportunities`: 543 events, 7 213 evaluated market
keys, 6 439 opportunities in 1.6 s; Tipos×Fortuna 5 497 (4 785 confirmed, 712 provisional because of
`tipos_ah_half`), Fortuna×Tipos 550 (525 / 25), Tipsport×Tipos 391 (basis `unknown`, 1 provisional),
Bet365×Tipos 1 (`reference_only`). Kinds: per key 5 510, line pairs 409, axis covers 201, combos 256, legacy
cross 63.
Basis `strict` never occurs: Fortuna and Tipos always differ in the postponement window, Tipsport and
Bet365 have no rulebook. These are synthetic prices, not opportunities.

Still lost after the second pass: 41 205 unclassified selections (player props ≈ 25 600, correct score
≈ 3 300, first/next goal ≈ 1 700, HT/FT correct score and exact goals ≈ 1 100, DC combinations ≈ 900,
multigoal/margin variants ≈ 800, corners ≈ 770, odd/even ≈ 570, other ≈ 6 200) and 4 672 in unusable
fixtures.

### Third pass (adapter mappings, `feat/remote-server-market-coverage`, 4cb6851 → b4f7d72)

`tools/market_coverage.py`: every `tests.recorded()` row of all eight packages in isolation through
`OddsStore` + `bridge.export`; baseline = `git archive 4cb6851` on `PYTHONPATH`. "Exported" = markets /
role-carrying offered selections the scanner receives (not evaluability). The DOXXbet hockey detail is not
in `recorded()` (package tests: 20 → 26 classified markets there).

| book | exported events | exported markets | exported selections | (sport, key) stems |
|---|---|---|---|---|
| Bet365 | 1 | 1 | 3 | 1 |
| DOXXbet | 365 | 554 | 1 403 | 7 |
| Fortuna | 77 | 643 → 644 | 1 659 → 1 661 | 74 → 76 |
| Nike | 3 → 4 | 18 → 87 | 47 → 196 | 6 → 20 |
| Stake (synthetic) | 4 | 21 | 46 | 21 |
| Synottip | 1 | 46 → 100 | 94 → 331 | 7 → 21 |
| Tipos | 283 | 6 384 → 6 635 | 17 064 → 17 884 | 155 → 171 |
| Tipsport | 182 | 392 → 396 | 834 → 844 | 33 → 37 |
| total | 916 → 917 | 8 059 → 8 438 | 21 150 → 22 368 | |

Collected selections unchanged (72 487); Nike collected markets 172 → 178 only because derived `/double`
markets are now split from 1X2 bets that sat in the promo box. Cross-book (sport, stem) groups 93 → 104, all
`unverified` (no profile approvals).

Defects fixed: Fortuna `0w-0r` (2nd-period handicap exported as whole-match `rt_ah`), Tipsport
`WINNER_HALFTIME` with `label="2.pol"` exported as 1st half, Nike promo box (`boxes[].special`, all 92 bets
of the event) treated as a market variant, DOXXbet 1X2 without double chance dropped / empty DC emitted,
Bet365 InPlay market type lost (`MA.ID` of the header carrying `CN`), Stake undocumented specifiers accepted.
New rules: Nike half-time result/DC/DNB/totals, team (half) totals, whole lines; Synottip half-time
result/AH/totals, European handicap (line = a − b, price-checked against AH), team half totals, 1X2 × total
combos; Tipos hockey period and basketball quarter team totals, tennis player games and sets total,
basketball Q1 margin, winner × points combos, soccer/handball HT/FT; Tipsport basketball half points,
volleyball 2-way winner, named half-time detail tables; Fortuna hockey regulation BTTS; DOXXbet hockey period
result/DC/DNB/totals/BTTS and basketball winner incl. OT.

Still unclassified (missing evidence, per package `COVERAGE.md`): Fortuna player props (1 358 of 1 843) and
bet-builder; DOXXbet soccer/handball `uf:1` (regulation clause), handicap side/sign; Synottip BTTS/DC/DNB
(rulebook defines no settlement), ranges; Nike odd/even, cards, first goal, combos; Tipos props, odd/even,
exact sets; Tipsport `WINNER_GAME`, esports, hockey/handball totals (overtime scope), DNB; Bet365 hockey
(overtime clause) and in-play fixtures without participants; Stake everything beyond the legacy table (no
raw response with template/outcome names).

## Known limits

* Same-line whole and quarter line pairs (profitable only through the refund) are not evaluated.
* Cross-family covers exist only on one axis (`_axis_covers`); combos are never mixed with plain markets.
* Correct score, HT/FT correct score, DC combinations (covers, not partitions), odd/even, corners, cards,
  player props, tennis game winner, esports maps stay collected and visible in coverage but unclassified:
  * player props are one-sided ("1+ / 2+" ladders, "scores – yes"): no leg pays when the player records
    nothing, so no cover exists whatever the settlement; Tipos also voids soccer player bets for
    non-starters (14/16/o, amendment of 08.09.2026) while Fortuna voids only non-playing participants
    (13.1.o) – asymmetric void even for two-sided lines;
  * cards: Tipos counts booking points (11/8/l, yellow 10, red 25) or cards with red = 2, Fortuna counts
    yellow cards without a published rule – different units;
  * corners: Tipos counts taken corners only (14/7); Fortuna has no published corner rule;
  * correct score lists differ per book and lack a residual bucket (Tipos 45, hockey 5 with placeholder
    prices 50.0) – incomplete partitions; Tipos "Multigóly" 55 prices contradict exact goals 29.
* Settlement profiles remain unapproved (`SETTLEMENT_ENFORCED` empty): every opportunity still carries
  the "rules not verified" warning.
* Tennis game totals/handicaps assume a tie-break counts as one game; Fortuna (14.15) and Tipos (11/8/a)
  say so, Tipsport rules are not available. Retirement risk is attached to every tennis/table-tennis market.
* Soccer goal totals from Tipsport stay unmapped (90-minute rule of the endpoint unconfirmed, AGENTS.md);
  handball and hockey Tipsport totals/handicaps stay unmapped (overtime scope unproven).
* Bet365: no new rules (only soccer type 40 has published-rule evidence); hockey 972/973/1530 overtime
  scope and most in-play fixtures without participants block it.
* Darts, e-football, snooker, baseball, golf, badminton have no sport mapping (draw/leg/frame semantics not
  modelled); outrights without participants stay out.
* Hockey 2-way winner + DC cross (`crossot_`) stays hockey-only; handball has league games without
  overtime, so a 2-way winner there is not provably exhaustive.
