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
| 11 | Odds Inspector compatibility (mandatory) | the universal inspector shows this bookmaker correctly without inspector changes | `scripts/check_inspector.py <key> [--inspector <worktree>]` on `recorded()`; checklist and fallback in `references/inspector.md`; result in VERIFICATION.md |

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

## Operational acceptance — separate verdicts, not one “done”

Apply to current integrations as well as new ones. Fill the mandatory matrix in
`templates/VERIFICATION.md` and use it in the final report. Each verdict needs evidence, date/duration,
configuration, tested scope and remaining gaps. Use OVERENÉ (verified), NEOVERENÉ (unverified),
NESPLNENÉ (failed) or NEPOUŽITÉ (not applicable, with reason). Missing observation is NEOVERENÉ;
a demonstrated violation is NESPLNENÉ. The remaining-behavior row is a list, not a pass/fail verdict.

| Verdict | Minimum evidence for the stated scope |
|---|---|
| Native operational readiness | Run the documented one-command collector with no browser/extension/session dependency or manual navigation. Observe automatic discovery, continuous collection, real updates, freshness and permitted recovery/fail-closed behavior; standard `/odds/v1` and the mandatory Inspector checklist. Bookmaker configuration/protocol differences are allowed; see `architecture.md` |
| Browser-dependent operational readiness | Transport decision, exact startup/manual/session dependencies and the same runtime/contract/freshness/recovery checks for its actual scope. Running in a browser does not prove completeness |
| Offline implementation correctness | Recorded mapping, semantics, continuity/recovery, false-arbitrage tests, evidence and mechanical/Inspector contract gate outputs. Proves only these inputs, never real operational readiness |
| Verified real PREMATCH collection | Real catalogue discovery and event-detail collection with prices; observed refreshes, additions/removals or documented unobserved lifecycle cases; runtime coverage and freshness for a stated interval |
| Verified real LIVE collection | Real discovery and event markets/prices with actual price/detailed availability updates reaching the contract/export, not just overview scores; continuity, freshness and observed recovery limitations for the interval |
| Comprehensive coverage | Independently declared-vs-collected sports, competitions, events, markets, selections/prices where available, PREMATCH and LIVE separately; automatic enumeration and pagination completed, no undisclosed skipped branches/caps; `coverage.md` evidence |
| Remaining unverified behavior | Explicit list of unexercised modes, lifecycle, capacity/duration, freshness, recovery, semantics and access assumptions, with impact and the bounded check/prerequisite needed; “none” must be scoped, not an unlimited claim |

An HTTP success, WebSocket handshake, subscription ACK or local `/odds/v1` export proves only that
individual step. None, nor a passing mechanical gate, establishes operational completeness.
Offline replay of recovery is not a real recovery observation; report the two separately.

For operational acceptance, all applicable target criteria in `architecture.md` must
be evidenced: readiness of the chosen transport, real collection in every claimed mode, comprehensive accessible
coverage, existing semantics/fail-closed requirements and mandatory Inspector compatibility. If the
bookmaker genuinely has no mode, cite evidence of absence, not merely an empty response. Filters,
manual-tab-only collection, missing denominators or unobserved updates cannot be called comprehensive.
Native readiness and comprehensive coverage remain separate verdicts even when one passes.

Record the exact launch command/configuration, consent scope and independent bookmaker request budget.
Use a stated interval; show source/contract/export prices over time, observed suspension,
reopening/removal and recovery where available, and account for lifecycle cases not observed.
Inspector reads only `/odds/v1` and must not generate bookmaker requests (`inspector.md`).
For browser collectors explicitly record automatic vs manually opened-view coverage, session renewal
and failure behavior. Research/browser consent and production architecture approval remain separate.

## Gate before reporting

```
export PYTHONPATH="$PWD"
cd "$(mktemp -d)"
python -m surebet.bookmakers.<key>.tests
python -m surebet.ingestion evidence <key>
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" <key> [--inspector <worktree>]
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" --all
python -m surebet.tests                    # Python 3.11, 3.13, 3.15 in separate clean environments
```

plus the isolated demo from `README.md` (temporary working directory, blank `TELEGRAM_*`). Report the
last output line and exit code of each in VERIFICATION.md. A command you did not run is reported as not run.
Exit 0 is the offline/mechanical gate, not a substitute for the operational verdict matrix above.
