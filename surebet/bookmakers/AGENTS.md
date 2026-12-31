# Bookmaker Collection Guide

Applies to PREMATCH collection, ingestion, matching and odds freshness: `surebet/bookmakers/`,
`surebet/ingestion/`, `surebet/cdp_gateway/`, `tools/bet365-cdp/`. Root rules in `AGENTS.md` also apply.
Reader telemetria (`reader-memory.json`): kontrakt C14 v `docs/SHARED_CONTRACTS.md`,
implementácia `surebet/ingestion/reader_memory.py`.

Core principle: **collect all accessible native data; classify only what is sufficiently understood.**

## 1. Authorization and hard limits

- The owner has attested permission for PREMATCH collection and the related engineering, diagnostics and production
  testing. Do not ask again for ordinary requests, session setup, approved proxy use or tests the task covers.
- It does not cover private/account-only functions, placing bets, altering accounts or work outside PREMATCH
  collection. It does not authorize a deploy or live requests in a task that excludes them.
- Never solve, evade or disguise a challenge, CAPTCHA or anti-bot control. Never rotate IPs to escape a restriction,
  spoof identity or bypass a provider denial. Use a supported access method or stop.
- Ask only for a genuinely missing prerequisite (credentials, a provider-specified method) or for work out of scope.

## 2. Shared architecture

- Flow: adapter/collector → scheduling and rate control → Gateway/ingestion → OddsStore → Inspector and Scanner.
- An adapter is a package `surebet/bookmakers/<key>/` with `INFO` in `__init__.py` and `build()` in `adapter.py`,
  discovered by `surebet/ingestion/registry.py`. Keep INFO import-light; `build()` performs no network I/O.
  `ingestion.adapter.BaseHttpAdapter` owns per-stream builders; keep `collect()` and `resync(source)`
  under the same adapter lock (MonacoBet). Gateway readers use `ingestion.wire.BaseChromeAdapter.from_config(INFO)`
  (Chance). Explicit `INGEST_REMOTE` skips `build()`; set `REMOTE_ADAPTER` for that path. Tipsport keeps
  receiver-specific readiness and diagnostics in `build()` only.
  Empty exports fail closed. Implement `docs/SHARED_CONTRACTS.md`. Registration grants no permissions.
  `INFO.session.account_access_stopped` governs account access only. Keep PREMATCH source controls independent.
- Never build a bookmaker-specific matcher, event identity, scheduler, AdaptiveRate, revalidation queue, OddsStore,
  Review Queue or proxy manager without proving that the shared one cannot support the need.
- `enabled=false` blocks scheduling and collection through every startup path, including explicit start commands and
  persisted state. An enabled source must appear in the generated PREMATCH plan.
- Installed, enabled, active unit and ingesting are four different states. A source is operational only when it
  delivers correctly identified, timestamped observations through the pipeline.

## 3. Request budgets and AdaptiveRate

- Each bookmaker has its own budget, AdaptiveRate controller, learned state, proxy config and access state.
- Ceilings live in `surebet/source_budgets.json`. They are **maximums, not targets**; never force constant maximum
  traffic. Verify the effective ceiling: a lower override, minimum interval or worker limit may apply.
- All collector-owned HTTP traffic counts against its bookmaker's budget, across workers and browser contexts.
- Preserve learned state. Reset or migrate it only for a specific, justified reason, never to make a new config
  appear active.
- Keep pacing, bounded concurrency, `Retry-After` handling and backoff.

## 4. HTTP errors

An error is evidence about one request path, not proof of a permanent block or of a login requirement. It is also not
permission to continue unchanged.

| Response | Action |
|---|---|
| 400 / 422 | Check request schema, parameters, endpoint, payload. |
| 401 | Check the required session context and access method. Do not assume a user login without evidence. |
| 403 | Treat that path as denied unless evidence shows another cause. Do not bypass or keep retrying. |
| 407 | Diagnose proxy authentication/configuration. |
| 429 | Respect `Retry-After`, apply backoff, tune rate and concurrency. |
| Challenge / CAPTCHA / anti-bot | Save safe diagnostics, pause the affected flow, find the supported access method. |
| 5xx, timeout, DNS, TLS, connection | Separate provider failures from local transport, proxy and infrastructure. |

- Also distinguish: HTTP 200 with unexpected HTML or an invalid payload, an application-level denial inside a 200,
  and local parser/ingestion failures. Never collapse them into a generic "authentication required".
- **Stale persisted errors:** check timestamp and provenance before calling a source blocked. An old stored
  429/401/challenge is not a new upstream response.
- Monitor counts PREMATCH responses from `PoliteHTTP.metrics()` and CDP `traffic.mjs` windows (C14).
  Preserve their source, timestamps and unknown values; never add overlapping windows.
- Gateway (C4/C12): keep one post-ACK pump worker per site and verify each ticket independently.
  Never publish a retired source's package or review evidence after rotation.
- PREMATCH export: check vector references before projecting markets. Keep current timestamps, strict JSON and one complete line per fixture across block boundaries.
- Log timestamp, source, operation, method, path, status, content type, `Retry-After`, safe parameters and
  correlation ID. Never log cookies, tokens, credentials or sensitive bodies.
- Never return an empty market list for an access challenge without a clear source status and reason.
- Niké Gateway: `sites.nike.package.parse_error_counts` breaks down the package's `parse_error` by fixed
  operation and reason codes. Never add package and site rejections or include input or exception text.
  The local `status.json` snapshot `budgets.nike.empty_details` counts captures before upload. Keep
  correlation in generation-local RAM and never use these counts as acknowledgements or retry signals.
- **SYNOTtip only:** approved policy is a source-wide STOP at the 10th genuine upstream 401 classified
  `auth_required` within a rolling 5 minutes, then explicit recovery. Record the first nine without stopping the
  source, without aggressive retries and without treating them as fresh data. Count each response once. Not valid
  for 403, 407, 429, challenges or explicit denials. Verify the effective implementation before relying on it.
  Local `budgets.synottip.full_attempts` covers active categories including those outside F2.
  Keep correlation in generation-local RAM; absent ACK is unknown and never a retry signal.

## 5. Proxy

- `DIRECT` and `PROXY` are explicit, distinguishable modes. Missing, unreadable or invalid required proxy config
  **fails closed**; never fall back silently to direct.
- Config is per bookmaker, even if an endpoint is shared. Reuse another bookmaker's endpoint or credentials only with
  explicit owner approval, and never merge budgets or state.
- Tipos uses its approved proxy. Tipsport may use the same endpoint through its own separate configuration when the
  task selects it.
- Record the route actually used without exposing secrets.

## 6. Browser, CDP and WebSocket transport

- Choose native HTTP, browser session + HTTP, Chrome/CDP or a hybrid by what is supported and reliable for that
  bookmaker, not by what another one uses. There is no repository-wide browser ban.
- Use a dedicated isolated context/profile. Never touch or close unrelated tabs or contexts.
- Count requests against the budget **before sending** wherever the path can be controlled. Do not claim complete
  enforcement if some path is unobserved.
- Prevent uncontrolled reconnects and background traffic. Open a WebSocket only if PREMATCH needs it; monitor
  handshakes, state, frames and bytes separately.
- On shutdown stop owned requests and connections and release only owned browser resources.
- **Legacy Tipsport in-play feed** (`surebet/tipsport_feed/`, `extension/`) has its own rules: passive capture, manual
  start, operator-run Chrome. They do not restrict the Tipsport PREMATCH adapter. Read its docs before changing it,
  and never let in-play and PREMATCH observations overwrite each other.

## 7. Native identity and settlement

- Preserve native event, market and selection IDs, family/type, lines, handicaps, totals, periods, units, specifiers,
  outcome orientation, availability, start time and source timezone, original labels, source and local timestamps.
  Never replace native identity with display names or price similarity.
- Answer three questions separately: same real event? same proposition? compatible settlement rules?
- Keep differences in regulation/overtime, periods and sets, handicap sign, lines and units, push/refund/void and
  dead heat. Never infer settlement from names or prices.
- Uncertain settlement stays visible with a warning and is never represented as verified.
- Classifying a new market requires evidence of its proposition and settlement plus focused tests.

## 8. Confirmation and freshness

- A selection gets a new confirmation time only when that exact market/selection was observed in a successful
  response. An event header, HTTP 200, request attempt or neighboring market does not refresh it.
- A selection missing from a partial or filtered response is neither refreshed nor proven removed.
- Failed, incomplete or ambiguous responses never renew freshness. Late responses never overwrite newer data.
- Keep source observation, local receipt and confirmation times distinct. Process age and last successful request are
  not market age.

| PREMATCH policy (verify effective config in `surebet/ingestion/freshness.py`) | Limit |
|---|---|
| Candidate TTL (does not authorize publication) | 300 s |
| "Fresh enough" shortcut | 15 s |
| Actionable publication age | 30 s |
| ROI ≥ 10 % | 15 s |
| ROI ≥ 20 % | new confirmation after detection, max 15 s old |

A high-ROI opportunity may be shown for review with a warning, never as verified while confirmation or settlement
compatibility is missing. Never loosen these rules to show more opportunities.

## 9. Revalidation flow

1. Scanner identifies the exact bookmaker event, market and selection.
2. The shared revalidation mechanism requests confirmation.
3. The collector obtains a new source observation.
4. Snapshot native identity (including the canonical esports title) before I/O or waiting. Capture the exact
   observation and C1 availability restrictions before pumping; CDP validates its ticket.
5. Each OddsStore must match that evidence. Suppress undelivered and explicitly contradicted prices across cycles.
   Pass actual response coverage separately from the requested proof. Retained offers and filtered omissions
   give no evidence of removal. Only the adapter may coalesce forced native work before sending.
6. Scanner recalculates the whole opportunity from the latest observations.
7. Publication rules decide whether it can be shown as verified/actionable.

Resolve concurrent selections independently; deduplicate in-flight work without merging confirmation identities. One
selection never confirms another. An absent, stale or unconfirmed leg blocks verified publication.

## 10. Matching and Review Queue

- Use the shared matcher. Similar prices do not prove a match, and no internal conflict does not prove a mapping.
- Before offline `match_eval report`, [check annotations](../../README.md#offline-kontrola-anotácií-párovania).
  Resolve conflicting verdicts or sources manually, including `unsure` alongside a decisive label.
- Keep evidence and confidence for automatic mappings; ambiguous ones stay reviewable.
- Unknown markets go to the shared Review Queue/export, never dropped or guessed.
- An opportunity marked as wrongly matched goes to the Review Queue with its evidence. Manual corrections feed the
  shared mapping workflow; keep export, manual research and import in the established format working.

## 11. Tests

Run from a temp directory with `PYTHONPATH=<repo>`: `python3 -m surebet.bookmakers.<key>.tests` for the adapter,
`python3 -m surebet.ingestion.tests` for shared ingestion, `python3 -m surebet.tests` for the full offline suite.
Run `python3 "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" --all`
with `PYTHONPATH` set to the repo root. Keep evidence in `docs/bookmakers/<key>/` or the existing package.
Use sanitized fixtures only; live requests need explicit authorization in the task.
