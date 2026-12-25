# Market semantics: collect everything, compare only what is proven

Two separate jobs. Do not let the second shrink the first.

1. **Collect**: every market and selection the bookmaker sends goes into the contract, unchanged in
   meaning, with its native ids, names, status and price. No allowlist.
2. **Classify**: a market gets `Semantics` only when its settlement is proven identical to the scanner
   market it would be compared with. Everything else gets `semantics=None` and a `note` saying why.

A wrong classification produces a fake arbitrage and a real loss. A missing classification only
produces a counter in the coverage report. When unsure, do not classify.

## Evidence standard

A rule in `mapping.RULES` needs an `evidence` string that points to at least one of:

- the bookmaker's published betting rules for that market (quote the sentence about extra time / period),
- an explicit machine field in the data (e.g. market-type group `…(incl._ot…)`, a `period`/`scope` field),
- recorded data that can only be explained one way (e.g. a 3-way market with a draw selection in ice
  hockey must be regulation time).

Not evidence: the display name looks like another bookmaker's name; a legacy provider in this repository
mapped it that way; "it is usually like this". Legacy mappings are leads to verify, and where they
cannot be verified the rule is carried over with `evidence="legacy: <file>:<line>, unverified"` and listed
in COVERAGE.md "Sémantika trhov" as unverified — never silently.

Before carrying a legacy rule over, run the legacy parser on the recorded raw responses and check that
the rule **actually fired** in production. A rule that never matched real data (e.g. Fortuna hockey
handicaps: raw outcome names contain NBSP, the legacy `split(" ")` never matched) has no track record —
keep that market unclassified with that reason instead of "reviving" it. When a legacy source exists, an
equivalence test with it as an oracle (same prices for every market it emitted) is mandatory.

Key by the native **market-type id/code**, not the localized name, whenever the bookmaker has one.
Name-keyed rules must also pin the sport and the exact outcome-name set. Do not read a period from a
code suffix that merely looks like one: Tipsport `WINNER_3W-1/1` (match) and `WINNER_3W-1/2` (1st half)
share a group number, so the period had to come from the table name. Prove each dimension from a field
whose meaning is documented or visible in at least two recorded markets.

## What must be decided for every classified market

| Dimension | Field | Typical trap |
|---|---|---|
| What is bet on | `family`, `way` | 2-way "winner" (draw refunded or impossible) vs 3-way 1X2; draw-no-bet is its own family |
| Which part of the event | `period` | match vs 1st half / 1st set / a period; "rest of match" is not `match` |
| Regulation vs extra time | `scope` | hockey/basketball/handball: 1X2 is regulation, moneyline includes OT/SO; soccer cup ties: 90 min vs "to qualify" (do not classify "to qualify") |
| What is counted | `unit` | goals vs points vs sets vs games vs maps; corners/cards are not goals — leave unclassified |
| The line | `line` | take it from a numeric field; confirm sign convention for handicaps (line belongs to home); Asian quarter/whole lines can push → the engine prices them only in a conservative line pair (`arbitrage._line_pairs`, push = zero payout), so the exact line and sign still have to be right |
| Team scope | `side` | team totals ≠ match totals |
| Selection roles | `roles` | role order from codes, never from display order; the outcome set must match exactly |
| Participants order | `Fixture.home/away` | some feeds list away first (US sports) or swap on neutral venues |

Sports whose scanner name does not exist (`semantics.SPORTS` keys are the scanner sports) stay
`sport=None`; e-sport or virtual versions of real sports are never mapped to the real sport.

## Refuse to classify when

- the market carries an unknown variant/specifier/flag (boosted, "early payout", combined, player-based),
- the outcome set is not exactly the expected set (extra "neither", "any other", ranges),
- two markets of one fixture would map to the same meaning and line (the bridge then drops both as
  `duplicate_key`; find the distinguishing field instead),
- line fields disagree with each other or with the name,
- the fixture is an outright/long-term bet, a special, or has no two participants.

## False-positive catalogue (each needs a regression test with THIS bookmaker's data)

| Looks comparable | Why it is not |
|---|---|
| Hockey "Winner" vs "Match result" home | incl. OT/SO vs 60 min |
| Hockey/basketball totals incl. OT vs regulation totals | different settlement on OT games |
| Over 2.5 vs Over 3.5; handicap −1.5 vs +1.5 | different line / sign |
| 1st half 1X2 vs match 1X2 | different period |
| Tennis/volleyball sets total vs points/games total | different unit |
| 2-way winner vs 3-way 1X2 legs mixed | draw uncovered |
| Same event, LIVE price vs PREMATCH price | different state of the game |
| Suspended/locked market still carrying last price | not bettable |
| Price older than `max_age`, or source disconnected | not confirmed current |
| Same teams, different day (series, double-headers) | different event |
| Women/U21/reserve team with similar name | different event (matcher's job — still test names you emit are full names) |
| Two brands of the same company | same book: set the same `INFO.family` |

The generic versions of these are already asserted in `surebet/ingestion/tests.py`
(`test_arbitrage_false_positives`). Your tests prove that *your mapping* puts this bookmaker's real
markets on the right side of each line.

## Adding meaning the engine does not know yet

`semantics.engine_market` returns a reason (shown as `engine_unsupported`) for meanings without a scanner
key. That is the correct end state for a new bookmaker. Extending the engine vocabulary is a separate
change: new period/unit/family in `ingestion/semantics.SPORTS` / `engine_market`, support in `markets.py` / `arbitrage.required_outcomes`,
and false-positive tests across every source that could emit that key.
