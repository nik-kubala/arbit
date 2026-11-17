# Test matrix for a bookmaker adapter

Repository conventions: plain `assert` in `test_*` functions, a `run()` that calls them, offline only,
deterministic recorded data, injected clock, no secrets. `python -m surebet.tests` discovers
`surebet/bookmakers/<key>/tests.py` and `tests_*.py` through the registry — no registration edit.

Run during development: `venv/bin/python -m surebet.bookmakers.<key>.tests`.

## Required tests

| # | Test | Proves | How |
|---|---|---|---|
| 1 | Recorded data valid, nothing lost | completeness of mapping | `testkit.recorded_problems(recorded()) == []`; fixture/market/selection counts equal counts taken from raw captures |
| 2 | Sports from catalogue | no silent sport loss | catalogue ids == `mapping.SPORTS` ∪ documented unmapped |
| 3 | Semantics rules | correct meaning | for each rule: a real recorded market → expected `Semantics` + roles; mutated copies (extra outcome, variant flag, conflicting line) → `semantics is None` with note |
| 4 | Snapshot → delta → removal → resync | continuity | drive the adapter (or collector-side `HubSource`) with a fake client; `testkit.pump(source, store)` statuses — it accepts anything with `collect()`; `store.sources()` usable; removal disappears from `testkit.prices` |
| 5 | Unusable states | fail-closed | blocked/disconnected/first pass unfinished/thread dead → `Health.usable False` → `testkit.prices(...) == {}` |
| 6 | Coverage reporting | observability | declared matches catalogue capture; pending → 0; every filter/cap appears in `gaps` |
| 7 | Update-stream replay (if the bookmaker pushes updates) | delta correctness | replay the recorded stream → known final state; duplicate frame is a no-op; out-of-order and dropped frames make the source unusable until a snapshot; reconnect starts from a snapshot; suspension and deletion are reflected |
| 8 | Valid arbitrage + false positives | engine correctness for THIS mapping | through `testkit.pump` → `bridge.export` → `testkit.surebets(events, [testkit.rival(...)])`; one real opportunity found; each look-alike from `references/semantics.md` yields none |
| 9 | Equivalence with legacy source (if one exists) | no regression | same captures through the old parser and the new path → same prices for the markets the old one knew; differences listed and justified |
| 10 | `build()` from config | wiring | constructs without network; config knobs reach the client; filters appear in coverage gaps |

Delete a test that genuinely does not apply (no update stream, no legacy source) and say so in COVERAGE.md;
never leave `NotImplementedError` or an empty test.

## Details that bite

- **Wall clock**: `arbitrage.find_surebets` compares `Quote.expires` with real `time.time()`. Tests that go
  through the engine must build fixtures with `confirmed_at=time.time()`. Everything else uses an injected
  clock and capture time.
- **Two families**: the engine never returns a surebet inside one bookmaker family. Use
  `testkit.rival(ev, "OtherBook", {...})` for the opposing legs.
- **Threads**: construct the adapter with threads off (`threads=False`) and call the cycle method directly;
  no sleeps in tests.
- **Identity tokens**: if the adapter uses `Same(...)` tokens, test that an unchanged state yields a
  heartbeat (no fixtures in the delta) and that a changed price yields exactly that fixture.
- **Fixtures**: real captures, sanitized (`capture_summary.py --strict`), each documented in
  `fixtures/README.md` (date, how obtained). Large ones may be `.json.gz`. Synthetic data only for states
  that cannot be captured, and labelled as synthetic in the test name and COVERAGE.md.
- **Mutations over mocks**: derive negative cases by mutating real recorded objects rather than inventing
  payloads — invented payloads test your assumptions, not the bookmaker.
- **Do not test wiring or copies**: no tests that only check a field was copied or that a function was called.

## Gate before reporting

```
venv/bin/python -m surebet.bookmakers.<key>.tests
venv/bin/python -m surebet.ingestion evidence <key>
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py <key>
venv/bin/python -m surebet.tests            # Python 3.11
venv314/bin/python -m surebet.tests         # Python 3.14 (use whatever 3.14 venv exists)
```

plus the isolated demo from `README.md` (temporary working directory, blank `TELEGRAM_*`). Report the
last output line and exit code of each in VERIFICATION.md. A command you did not run is reported as not run.
