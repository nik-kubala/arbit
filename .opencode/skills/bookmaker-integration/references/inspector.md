# Odds Inspector compatibility (mandatory acceptance)

The universal Odds Inspector (`python -m surebet.inspector`, branch `feat/odds-inspector-history`, guide
`docs/odds-inspector.md` there) shows every bookmaker that appears in an `/odds/v1` export: one tab per
`Batch.bookmaker`, its own lane (store, change history in SQLite, cursor per source, SSE stream), the tree, event
detail, change feed, diagnostics and the manual arbitrage. It never collects and never calls a bookmaker.
**An adapter is compatible when the inspector needs no bookmaker-specific change to show it correctly.**
Compatibility is therefore proven on the contract, not by editing the dashboard.

## How it is verified

`python .opencode/skills/bookmaker-integration/scripts/check_inspector.py <key> [--inspector <worktree>]`
(offline, deterministic, uses `tests.recorded()`; `check_integration.py` runs it too):

- **Contract part (always).** Recorded fixtures go collector `OddsStore` → `wire.respond` JSON → reader
  `OddsStore`, the way the inspector reads them. Lossless ids/names/`extra`/all markets; no-op publish gives an
  empty delta; duplicate and out-of-order deltas are ignored; a lost delta makes the source unusable until a
  snapshot; collector restart (new epoch) is a snapshot; `Health.usable=False` stops the source; the bridge
  exports only open markets with `Semantics` from usable sources.
- **Inspector E2E (when an inspector exists in the root or in `--inspector`).** Starts the real inspector
  against a local export of the same fixtures plus a control bookmaker and checks over its HTTP API: tab,
  family, sources and PREMATCH/LIVE split, tree, every market of an event incl. unclassified ones (not
  arbitrage-eligible), `extra`, price move with observed previous/current value, suspension, reopening,
  redefinition (no fake move), stale (`expires` in the past), removal, unusable source, a burst of updates,
  export outage (`src_unreachable`/`src_reachable`), collector restart (`src_resync`, no fake moves),
  inspector restart (same history epoch, old entries kept), control bookmaker's history untouched, and zero
  outbound connections (HTTP(S) proxy trap; localhost exempt).
- **No inspector in this worktree** (integration branches start from `feat/bookmaker-ingestion`): pass
  `--inspector <path to a feat/odds-inspector-history worktree>`. Do not merge branches to get one. If none is
  available, the script prints `Inspector E2E: NOT PERFORMED`; VERIFICATION.md must say so with the reason and
  the command that completes it. An explicit `--inspector` without per-bookmaker lanes and history (the first
  dashboard version) is a FAIL, never NOT PERFORMED.

The script uses synthetic mutations of recorded fixtures. Adapter-specific transitions (how *this* bookmaker
reports suspension, removal, redefinition, blocked modes) stay in the adapter's own `tests.py` (rows 4, 5, 7
of `testing.md`); the inspector then shows whatever the contract carries.

## Acceptance checklist (VERIFICATION.md → „Kompatibilita s inšpektorom kurzov“)

For each item write *verified (by what)*, *not supported (why)* or *not verified*.

| # | Requirement | Evidence |
|---|---|---|
| 1 | Tab appears automatically; `INFO.bookmaker` unique, `INFO.family` = company | E2E tab + family |
| 2 | PREMATCH and LIVE as separate sources; an unsupported, unavailable or blocked mode is reported (`INFO.prematch/live`, `Health`, `Coverage.gaps`), never shown as empty-but-fine | script notes + adapter tests |
| 3 | Sports, competitions, fixtures, markets, selections, prices, native ids, `extra`/provenance, `url` only from the source | contract lossless + E2E tree/event |
| 4 | Coverage declared/pending/complete and `Health` per source | adapter tests (`coverage`), inspector Diagnostics |
| 5 | Snapshot → deltas → epochs/seq continuity → resync | contract part + E2E restart/outage |
| 6 | Price moves with observed previous/current value and time; no artificial change when nothing changed | contract no-op delta + E2E price move |
| 7 | Suspension, reopening, redefinition, removal and staleness each surface as their own state | E2E + adapter tests for native signals |
| 8 | Source-reported status (`status`, `Health`) stays distinct from inferred freshness (`confirmed_at` + `max_age`) | E2E stale vs suspended |
| 9 | Independent bookmakers and several technical sources of one family stay separate; same family never arbitraged together | E2E control bookmaker + `registry` family |
| 10 | Every collected market type kept, unclassified ones with `note` | contract lossless + `recorded_problems` |
| 11 | Markets without verified settlement semantics never reach arbitrage | contract bridge check + E2E `key=null` |
| 12 | Works with per-bookmaker streams and persistent history (restart keeps history, nothing evicted by others) | E2E inspector restart + control lane |
| 13 | Using the inspector causes no bookmaker request (inspector reads exports only; adapter does not fetch on read) | E2E proxy trap + code review of `refresh`/`boost` |
| 14 | High-volume updates, interruptions, reconnects: no lost or invented changes | E2E burst/outage + `testing.md` row 7 |
| 15 | This table and the script output are in VERIFICATION.md | `check_integration.py` |

## Migrating an adapter integrated before the gate

`tipsport` was integrated before this gate (`INSPECTOR_DOCS_MIGRATION` in `check_integration.py`). `bet365`, `fortuna`
and `tipos` are migrated (18. 11. 2026: commits `26155e3` on `feat/bet365-ingestion`, `f64d4b9` on
`feat/tipos-ingestion`, `74538e5` on `wip/fortuna-native-snapshot-20261118`); a branch without that commit fails the
gate until it carries the section. For keys still in the set, and only while their VERIFICATION.md has no
„Kompatibilita s inšpektorom kurzov“ section, the gate ends with `MIGRATION PENDING` and exit 2 instead of `FAIL`:
every check — including `check_inspector.py` itself — passed; only the record of it is missing. Exit 2 is not a pass.
A failing `check_inspector.py`, or any other problem, is exit 1 for them as for everyone.

1. On the adapter's own branch/worktree run
   `python .opencode/skills/bookmaker-integration/scripts/check_inspector.py <key> --inspector <feat/odds-inspector-history worktree>`.
2. Copy the section from `templates/VERIFICATION.md` to the same place in the adapter's VERIFICATION.md (after
   „Pokrytie“) and answer the checklist above with that run's output; add the command to „Spustené overenia“.
3. Re-run `check_integration.py <key> --inspector …` → exit 0. Then delete the key from
   `INSPECTOR_DOCS_MIGRATION` (the gate reminds you). New adapters are never added to that set.

## Rules

- No code for one bookmaker in `surebet/inspector/` and no separate dashboard. A display problem that only one
  adapter shows is a contract problem: fix the adapter or raise a design question.
- Never point the inspector or the script at the real bookmaker; it reads local exports only.
