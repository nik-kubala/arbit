# Tipsport – offline data fixtures (sanitized)

Source: user-provided Chrome/Safari HAR captures `tezt` and `asi`, captured 2026-11-05. These are historical snapshots, **not** live data.

This package intentionally excludes original HAR request headers, cookies, authorization, session/handshake frames, browser telemetry, unrelated endpoints, Firebase tokens, and other network data. It contains only sports-data REST response bodies and parsed incoming LE/LMEG Socket.IO patch payloads.

## Files
- `entities_snapshot.json`: response body from GET `/rest/offer/v1/live/in-play/entities` (tezt).
- `odds_snapshot.json`: response body from GET `/rest/offer/v1/live/in-play/event-groups/odds` (tezt).
- `event_groups_matches.json`: response body from POST `/rest/offer/v1/live/event-groups/matches` (tezt); first response of several.
- `updates_tezt.jsonl`: received `LE` and `LMEG` patch events from *the same capture* as snapshots.
- `updates_asi_separate_session.jsonl`: received `LE` and `LMEG` events from a **different capture**, useful for observing event shapes, but versions/state may not match the tezt snapshot. Do not apply these blindly to tezt snapshots.
- `snapshot_times.json`: client receive time (unix seconds) of each REST snapshot, computed as HAR `startedDateTime + time` of the matching request in `tezt`. Added for the parser; the JSON bodies above parse identically to the HAR response bodies, and `updates_tezt.jsonl` matches the HAR `LE`/`LMEG` receive frames.

## Observed shape
REST responses `entities_snapshot.json` and `odds_snapshot.json` use `patches[]` objects containing `version` and `value`.
WebSocket data are Socket.IO `42/<namespace>,[<event>,<payload>]` frames. Relevant events `LE` (entities) and `LMEG` (odds) have `{version, patch:[...]}`. They are pre-decoded into JSONL above.
`patch` is JSON Patch-like (RFC 6902) and can include array index changes (`add`, `replace`, `remove`, `move`). A JSON pointer index is not a stable match/opportunity ID.
Relevant odds fields: `matchEventGroups`, `matchId`, `eventGroups`, `eventGroupId`, `cells`, `info.odd`, `info.oppId`, `info.eventId`, `info.bettingEnabled`.

## Requirements for offline prototype
- Read snapshots and reconstruct the initial in-memory JSON state for LE and LMEG.
- Replay `updates_tezt.jsonl` in capture order; route LE and LMEG to separate state trees.
- Check version continuity and report gaps; on gaps, mark state stale, do not invent missing updates.
- Implement full JSON Pointer/JSON Patch semantics including `move` and array insertion/removal.
- Normalize match/market/selection fields and emit chronological odds-change events.
- Write replay tests for match mapping, versions, bettingEnabled, moved/removed cells, and stale data detection.
- Do not require Playwright or any access to Tipsport to develop/test the offline parser.
- Any future live integration should use a permitted source; do not implement bot-evasion, login automation, or blocked-endpoint retries.

Sensitive data have been stripped by selecting sports-only response bodies and decoded odds/entity events, rather than copying raw HAR records. Nonetheless, review fixture contents before placing them in public repositories.
