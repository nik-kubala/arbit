---
name: bookmaker-integration
description: Use when adding a new bookmaker or odds source to the surebet scanner, porting a legacy provider or research branch onto the ingestion contract, extending an adapter's sports/markets/LIVE coverage, analysing a HAR or WebSocket capture of a betting site, or debugging missing markets, coverage gaps or a false arbitrage that involves one bookmaker's data.
---

# Bookmaker integration

## Overview

A bookmaker enters this scanner through exactly one boundary: a package `surebet/bookmakers/<key>/` whose
adapter emits contract batches (`surebet-odds/1`). The shared ingestion layer (`surebet/ingestion/`) does
continuity, staleness, export to the arbitrage engine and coverage reporting. The adapter's job is
**collect everything, describe meaning only where proven, and make every loss visible**.

Invoke: `@bookmaker-integration <bookmaker name> <site URL> [paths to captures or notes]`.

## Iron rules

1. **Collect all, classify few.** Every sport, event, market and selection goes into the contract. Only
   markets with settlement evidence get `Semantics`. No allowlists copied from legacy code.
2. **No evidence, no claim.** Coverage is declared-vs-collected numbers; semantics need a cited source;
   "inspected the site" is only said when you did. Unknown is written down as unknown.
3. **Fail closed.** When the adapter cannot vouch for its state it reports `Health.usable=False`; prices
   carry `confirmed_at` + `max_age`. Never keep serving the last known prices.
4. **The engine does not learn bookmaker names.** No scanner market keys (`h2h`, `totals_2.5`…) anywhere
   in the package's non-test modules — not even inside notes or evidence strings (the gate scans string
   literals); no `surebet.markets` import, no `os.getenv`. If the adapter seems to need a change in
   `arbitrage.py`, `matcher.py` or `bridge.py`, stop and report it as a design question.
5. **Read-only public data.** Start offline. Get explicit consent for real bookmaker requests, including
   scope, budget and stop rules; no standing permission or secrets in the repository.
6. **Native-first, browser-last.** Production acquisition must target a standalone native collector:
   `BOOKMAKERS=<key> python -m surebet.ingestion serve`. Browser-assisted research is not a runtime
   requirement. Investigate legitimate native paths first; browser-dependent production needs the
   evidence record per the exception gate in `references/architecture.md`.

## Git branch and worktree isolation

The integration baseline is `feat/bookmaker-ingestion`.
Never use the session's current branch as the baseline
unless it is explicitly the designated integration baseline.

For each bookmaker integration:

1. Verify that the integration baseline exists and contains
   the expected ingestion architecture.
2. Create a dedicated branch and worktree from
   `feat/bookmaker-ingestion`, named `feat/<key>-ingestion`.
3. If a suitable dedicated branch/worktree already exists,
   reuse it instead of creating a duplicate.
4. Inspect existing bookmaker-specific branches only as
   references. Never automatically merge them.
5. Perform all implementation, testing, and documentation
   inside the dedicated worktree, regardless of the
   session's original working directory.
6. Preserve existing branches, worktrees, and uncommitted
   changes. Never automatically push, merge, or delete.

Handle Git preparation autonomously.

## Workflow

Work through the steps in order; keep a todo per step. Do not ask the user what the repository can answer.

1. **Inputs.** Bookmaker name, site, optional captures/notes. Derive `key` (package name), `bookmaker`
   identity (e.g. `NikeSK`), `family` (company; brands of one company share it). Decide the discovery
   mode: *autonomous* (browser/network tools available) or *user-assisted* (captures, existing fixtures,
   notes).
2. **Orient.** Read `references/architecture.md`, then skim `docs/ingestion-architecture.md` and the
   reference adapter `surebet/bookmakers/fortuna/` (`mapping.py`, `adapter.py`, `tests.py`,
   `INTEGRATION.md`). Search for prior work on this bookmaker (branches, `docs/`, `surebet/providers/`,
   feed packages, fixtures) — recipe in `references/discovery.md` step 0.
3. **Discover.** Follow `references/discovery.md`: enumeration from the catalogue root down to all
   markets of one event, identity, market structure, update transport, limits. For captures run
   `python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <files…>`. Record findings as
   fact (with source) or hypothesis while you go.
4. **Decide the strategy** using the native-first decision gate in `references/architecture.md`:
   documented native alternatives, snapshot/update sources, recovery, refresh tiers and deployment
   placement. Before implementing or adopting a browser-dependent exception, write the exception record
   described in `references/architecture.md`. Reuse matching `ingestion/transport/` pieces; keep
   site-specific state machines in the package.
   For polling, use the existing independent rate controller. Record the authorized hard ceiling and
   its evidence before enabling any increase; browser defaults and successful responses are not
   authorization. See [rate policy](../../../surebet/bookmakers/AGENTS.md#3-request-budgets-and-adaptiverate).
5. **Scaffold.** `python .opencode/skills/bookmaker-integration/scripts/scaffold.py <key> --bookmaker <Id>
   --family <Family> --site <url>`. Put new sanitized captures into `fixtures/` (`capture_summary.py
   --strict` must pass) and describe each in `fixtures/README.md`. If sanitized captures already live in
   the repository (e.g. a feed package's `fixtures/`), point `tests.FIX` at them instead of copying.
6. **Map.** `mapping.py`: sports from the bookmaker's own catalogue; every market kept; rules with
   evidence per `references/semantics.md`. Write `tests.recorded()` and the count assertions first — they
   tell you immediately when the mapping drops data.
7. **Adapt.** `adapter.py`: acquisition threads/client, `BatchBuilder` per source, `Health`, `Coverage`
   (declared from the catalogue, pending, complete, gaps naming every filter and cap), `ready`,
   `resync`, optional `refresh`/`boost`, `build()` from `surebet/config.py` (new knobs also in `web.py`
   `SETTINGS` and `.env.example`). Set `INFO.replaces` if a legacy source of the same identity exists.
   Native `serve` uses this ordinary adapter and the shared runner/store; no extra hub is needed.
   **Existing external collector** (including a browser exception): translation to batches
   lives in the package as a collector-side source (`hub_source.py`: `HubSource.collect()` +
   `HubExport.respond()`), the collector's HTTP server imports it and mounts `/odds/v1`, and `build()`
   returns `wire.RemoteAdapter(INFO, <collector url>)` — see `references/architecture.md`.
8. **Test.** Full matrix in `references/testing.md`, including update-stream replay (duplicate,
   out-of-order, dropped, reconnect), a valid arbitrage and this bookmaker's false-positive look-alikes
   through the real engine, and equivalence with a legacy source when one exists. Then prove **Odds
   Inspector compatibility** (mandatory, `references/inspector.md`):
   `python .opencode/skills/bookmaker-integration/scripts/check_inspector.py <key> [--inspector <worktree>]`.
   For polling, also exercise independent pacing, demand-driven increase, no increase without demand,
   backoff across restart, and terminal access restrictions with a local clock/mock.
9. **Measure.** `python -m surebet.ingestion evidence <key>`; read the unclassified and rejection lists —
   they are your to-do list or your documented gaps (`references/coverage.md`). For a running adapter:
   `python -m surebet.ingestion status` and `python -m surebet.ingestion explain <key> <fixture_id>`.
10. **Document.** Fill `INTEGRATION.md`, `COVERAGE.md` and `VERIFICATION.md` in the package; keep the
    template headings. In `COVERAGE.md` the `| `-rows of the evidence table are contractual (the gate
    compares them with a fresh `evidence` run); the per-record `###` details are informative — paste them
    as printed, never retype numbers. In `VERIFICATION.md` the section „Kompatibilita s inšpektorom kurzov“
    answers the checklist of `references/inspector.md`; an inspector E2E that was not run is written as
    `Inspector E2E: NOT PERFORMED` with the reason. Add the adapter to the lists in `AGENTS.md`/`README.md`
    if they enumerate adapters.
11. **Gate.** Run `python -m surebet.tests` first (fast feedback), then
    `python .opencode/skills/bookmaker-integration/scripts/check_integration.py <key> [--inspector <worktree>]`
    (it re-runs `evidence`, so refresh `COVERAGE.md` after every mapping change, and runs
    `check_inspector.py`), then the suite on the second Python version (3.11 and 3.14) and the isolated demo
    from `README.md`. Exit 2 (`MIGRATION PENDING`) exists only for adapters integrated before the inspector
    gate (`references/inspector.md` → migration); a new adapter must reach exit 0.
12. **Report** (Slovak, to the user): use the separate readiness/evidence verdicts in
    `references/testing.md` and `templates/VERIFICATION.md`, with limitations, unverified assumptions and
    exact next steps. Offline correctness, real PREMATCH, real LIVE, native/browser readiness and
    comprehensive coverage are not interchangeable. Recordings alone mean *not verified against the live site*.

## Subagent orchestration

Use subagents (see root `AGENTS.md` §5) when independent workstreams can
materially improve implementation quality or speed.

Consider delegating independent protocol research,
coverage analysis, semantic verification, and code review.

Keep the main agent responsible for architectural
decisions, implementation integration, and final validation.

Avoid unnecessary delegation, duplicated investigations,
and concurrent edits to shared files.

Do not force subagent usage when direct execution is
more efficient.

## Quick reference

| Need | Where |
|---|---|
| Contract fields, adapter API, deployment shapes, existing wiring | `references/architecture.md` |
| Enumeration/protocol checklist, capture analysis, safety rules | `references/discovery.md` |
| When a market may get `Semantics`; false-positive catalogue | `references/semantics.md` |
| Declared-vs-collected, evidence command, what COVERAGE.md may claim | `references/coverage.md` |
| Required tests and pitfalls (wall clock, families, threads) | `references/testing.md` |
| Package skeleton | `scripts/scaffold.py`, `templates/package/` |
| Capture inventory + credential check | `scripts/capture_summary.py` |
| Final mechanical gate | `scripts/check_integration.py` |
| Odds Inspector compatibility: checklist, E2E, fallback without inspector | `references/inspector.md`, `scripts/check_inspector.py` |
| Document skeletons | `templates/INTEGRATION.md`, `templates/COVERAGE.md`, `templates/VERIFICATION.md` |

Scripts are run from the repository root with the project interpreter (`venv/bin/python …`).

## Rationalizations to reject

| Thought | Reality |
|---|---|
| "The legacy provider maps six sports, I'll reuse that list." | That list is why coverage was poor. Derive sports from the catalogue; unmapped ones are still collected and reported. |
| "This market is obviously the same as h2h." | Names lie (OT vs regulation, 2-way vs 3-way). No settlement evidence → `semantics=None` + note. |
| "Tests pass, so coverage is complete." | Tests prove behaviour on recordings. Coverage is declared vs collected; without `declared` it is unverified. |
| "I'll add an env switch / mark it SUSPENDED to hide unverified data." | Use `Health`, `max_age`, `Coverage.gaps`, `semantics=None`. Status fields describe the bookmaker's state, not ours. |
| "The adapter can poll the collector's `/snapshot`." | Mount `/odds/v1` on the collector with `wire.respond` and use `INGEST_REMOTE`; continuity and loss detection come for free. |
| "No update stream in my capture, so polling is enough." | Absence from a capture is not absence. Check the live detail; if still unknown, list it as a gap. |
| "One native client got 403, so production needs Chrome." | It proves neither that every legitimate native architecture is impossible nor that a browser collector is justified. |
| "The command starts Chromium invisibly, so it is native." | Headless is still browser-dependent. Research tools and Inspector UI are not collector dependencies. |
| "I can't reach the site, I'll infer the endpoints." | Implement what evidence supports, ask for the specific missing capture, document the rest. Never invent endpoints. |
| "Replay/duplicate/gap tests are overkill for a first version." | They are the only proof the delta path does not corrupt prices silently. |
| "I'll ask the user which sports/markets to include." | The answer is always: all of them. Ask only for captures you cannot obtain. |

## Red flags — stop and correct

- A constant list of market names or sports acting as a filter before the contract.
- `COVERAGE.md` with adjectives ("complete", "all") and no numbers, or numbers older than the mapping.
- A test that asserts on your own intermediate structures instead of `testkit.prices` / `testkit.surebets`.
- `time.time()` inside `mapping.py`; `confirmed_at` set at mapping time instead of receive time.
- Storing a cookie "just for the fixture" instead of extracting the response body.
- Editing `surebet/arbitrage.py`, `matcher.py`, `main.py` or `ingestion/*` to make one bookmaker work.
- Code for one bookmaker in `surebet/inspector/`, a per-bookmaker dashboard, or an inspector view that makes
  the adapter fetch from the bookmaker.
- Browser-dependent production without the native investigation record.
- Manually opened views or HTTP/handshake/ACK/export success presented as comprehensive operation.
