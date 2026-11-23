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
totals_<line> ah_<home line> eh_<home line>`. Every legacy key keeps its exact string (sent.json, history
and dedupe depend on it); `format(parse(k)) == k` for all of them. `swapped_key` swaps sides and negates
`ah`/`eh` lines.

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
are allowed in every sport. Double chance / draw-no-bet keep their cross-only use (soccer, hockey DC).
BTTS only soccer and hockey. Lines must be finite multiples of 0.25 (limits: goals 100, points 400,
games 80, sets 7).

## Calculation (`surebet/arbitrage.py`)

* `required_outcomes`: 1X2 of any drawable segment is always 3-way; `eh_` is 3-way; totals and Asian
  handicaps are evaluated per key only for `.5` lines.
* `_line_pairs`: within one dimension (same sport, segment, scope, unit, side; family totals or ah) it
  pairs the upper leg (over / home) of one line with the lower leg (under / away) of another, from two
  different book families, when every integer final state is a **full win** of at least one leg
  (`full_win`). Quarter lines are split into the two half stakes; a push or half win counts as zero
  payout. With equal-return stakes, every state then pays at least the target return, so the profit from
  `calc_stakes` is a lower bound under both the Asian and the European whole-line convention. The market
  string is `"<upper key>~<lower key>"`; `markets.leg_key` resolves each leg, so revalidation, tracker,
  inspector, notifier and settlement keep working. Same-line whole/quarter pairs are never formed (they
  rely on the refund itself).
* Settlement risks (`settlement.risk_lines`): retirement / non-start / minimum duration now apply to every
  tennis and table-tennis market (games and set markets included).

## Tests

* `surebet/market_coverage_tests.py`: independent settlement model (Asian refunds and strict zero-refund)
  checks every found opportunity in every final state; false-positive catalogue (same whole/quarter line,
  gaps, half vs match, regulation vs OT, team vs match, set vs match, ah vs eh, same book family); 250
  random line ladders compared with a brute-force pair search.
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

## Known limits

* Same-line whole and quarter line pairs (profitable only through the refund) are not evaluated.
* No cross-family pairs (`ah` with `eh`, handicap with 1X2) – the soccer result stays 1 / X / 2 only.
* Correct score, exact goals, margins, combos, odd/even, corners, cards, player props, tennis game winner,
  esports maps stay collected and visible in coverage but unclassified.
* Settlement profiles remain unapproved (`SETTLEMENT_ENFORCED` empty): every opportunity still carries
  the "rules not verified" warning.
* Tennis game totals/handicaps assume a tie-break counts as one game at every book (Tipos and Tipsport
  rules not quoted for it); retirement risk is attached to every tennis/table-tennis market.
* Soccer goal totals from Tipsport stay unmapped (90-minute rule of the endpoint unconfirmed, AGENTS.md);
  handball and hockey Tipsport totals/handicaps stay unmapped (overtime scope unproven).
* Bet365: no new rules (only soccer type 40 has published-rule evidence); hockey 972/973/1530 overtime
  scope and most in-play fixtures without participants block it.
* Darts, e-football, snooker, baseball, golf, badminton have no sport mapping (draw/leg/frame semantics not
  modelled); outrights without participants stay out.
* Hockey 2-way winner + DC cross (`crossot_`) stays hockey-only; handball has league games without
  overtime, so a 2-way winner there is not provably exhaustive.
