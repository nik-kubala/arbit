# Coverage: measuring it instead of claiming it

"Complete" is a comparison between two numbers obtained independently: what the bookmaker says exists
and what the adapter holds. If either number is missing, the honest statement is "unverified".
Passing tests are not coverage evidence.

## Three layers of evidence

| Layer | Question | Tool | Goes to |
|---|---|---|---|
| Recorded | Does the mapping keep everything in the captures, and what reaches arbitrage? | `python -m surebet.ingestion evidence <key>` (reads `tests.recorded()`) | COVERAGE.md tables, verbatim |
| Declared vs collected (runtime) | Did a full pass fetch everything the catalogue declares? | `Coverage(declared, pending, complete, gaps)` in every batch → `python -m surebet.ingestion status` / `ingest_status.json` | COVERAGE.md "Dôkazy úplnosti", only from a real run you (or the user) performed |
| Independent reference | Does an independent path (site counters, a second projector, user's manual count) agree? | ad hoc; Fortuna example: `surebet/fortuna_validation` | COVERAGE.md, with date and method |

## `recorded()` — the contract of the evidence command

`surebet/bookmakers/<key>/tests.py` exposes

```python
def recorded() -> list[tuple[str, list[contract.Fixture]]]
```

one row per recorded response that contains events with markets (label = file name; add `[n]` when one
file holds several responses). Every row is mapped **in isolation** — when the runtime merges captures
(a hub, a cache keyed by fixture), build a fresh instance per capture, otherwise one fixture appears in two
rows and counts double. Fixture ids must be unique within a row (`testkit.recorded_problems` checks it).
Fixtures are produced by the real `mapping.fixture(...)`. No network, no wall clock (`confirmed_at` =
capture time, > 0).

Then, in the same test module, assert against numbers counted from the **raw** capture (count objects in
the JSON yourself): fixtures, markets, selections. The mapping must not lose one. The evidence command
reports per capture: fixtures (live), sports native → scanner, competitions, markets, market types,
selections (offered), classified markets (types), and what reached arbitrage (events / markets / quotes)
with every rejection reason and the most frequent unclassified types.

Paste the command output into COVERAGE.md unchanged. `check_integration.py` re-runs it and fails when the
document's rows differ from the current output — regenerate after every mapping or fixture change.

## Runtime coverage the adapter must report

- `declared`: counts taken from the bookmaker's own catalogue responses (`sports`, `competitions`,
  `fixtures`, `markets` — only the keys the catalogue really provides). Never derive `declared` from what
  you collected.
- `pending`: declared items not yet fetched (first pass in progress, failed detail requests, backlog).
- `complete`: `True` only after a full discovery pass finished without skipped branches.
- `gaps`: one human sentence per restriction — every configured sport/competition filter, every cap
  (max fixtures, max pages, horizon), every branch known to exist but not collected (outrights, virtuals,
  a tab that needs another endpoint), every protocol part not understood.
- `Fixture.complete=False` when the market list for that fixture is partial (overview subset);
  `Fixture.declared_markets` when the bookmaker states the count.

`coverage.measure` turns these into `problems` (collected < declared, pending, partial fixtures, market
shortfall, expired confirmations, store gaps/rejections). `python -m surebet.ingestion status` exits 1
while any problem exists. An adapter that reports no `declared` gets the standing problem
"adaptér nehlási známy rozsah ponuky – úplnosť sa nedá overiť" — that is intentional.

### Scope of a comprehensive claim

Report PREMATCH and LIVE separately, with the acquisition shape (native or browser exception),
date, run duration and configuration. Compare independently declared vs collected sports, competitions,
events, markets, selections and prices wherever a reference exists; a missing denominator remains
unverified, never inferred from the collected set. Explain differing catalogue/detail timestamps.

Prove automated root-to-detail discovery, every pagination branch, and how new/removed events and markets
are incorporated without manual navigation. Distinguish all accessible offer data from subsets restricted
by confirmed access limits, unsupported branches or configuration; keep each gap visible.
Collecting all markets in one capture or every manually opened tab is not comprehensive site coverage.

Native operation does not imply complete coverage, and a browser collector does not imply it either.
Keep these verdicts separate in VERIFICATION.md (`testing.md`). A short real run establishes only its
measured scope/interval, not future capacity or lossless continuity. Do not add hand-written comparison
rows to the generated recorded-evidence table; put runtime comparisons in “Dôkazy úplnosti”.

## Sports and competitions

The sport map comes from the bookmaker's catalogue capture: list every native sport id/name found, map the
ones that are scanner sports, and write the rest into COVERAGE.md as collected-but-unmapped. A test asserts
catalogue sports == mapped ∪ documented-unmapped, so a new sport on the site shows up as a failing test
or a `sport_unmapped` counter, never as silence.

## Freshness and recovery evidence

State, with the test that proves each:

- `max_age` per source and where the number comes from (heartbeat interval, polling tier × factor).
- What makes the source unusable (block, disconnect, gap, silence > `Health.ttl`) and that the bridge
  then exports nothing.
- Recovery: after gap/reconnect the next batch is a snapshot and state equals a fresh snapshot.
- Measured refresh intervals only from a real run with timestamps. The age of data at one moment is
  snapshot freshness, not a refresh interval — do not present one as the other.

## What COVERAGE.md must never contain

- "all markets are collected" without the declared-vs-collected numbers next to it;
- numbers copied from an older run after the mapping or fixtures changed;
- synthetic fixtures presented as evidence about the real site;
- silence about a known gap. Unknown, unverified and unsupported each get their own explicit bullet.
