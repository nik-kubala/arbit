# Architecture and contract cheat-sheet

Authoritative design document: `docs/ingestion-architecture.md`. Authoritative code: `surebet/ingestion/`.
If this file and the code disagree, the code wins — fix this file in the same change.

## Path of a price

```
bookmaker site ──► surebet/bookmakers/<key>/        adapter: discovery, protocol, parsing, market meaning
                     │  Batch (schema surebet-odds/1)
                     ▼
                   ingestion/store.py  OddsStore     latest state per (bookmaker, source); continuity; usability
                     │
                     ▼
                   ingestion/bridge.py export()      contract ─► models.Event/Quote; every drop has a reason
                     │
                     ▼
                   matcher.merge_sources ─► arbitrage.find_surebets ─► notifier
```

Everything left of the store is bookmaker-specific. Everything right of it must never learn a bookmaker's
name. An adapter that needs an engine change to work is a design error — stop and report it.

## Files you use

| File | Use |
|---|---|
| `ingestion/contract.py` | `Batch`, `Fixture`, `Market`, `Selection`, `Semantics`, `Health`, `Coverage`; `batch_problems`, `fixture_problems`, `bad_markets` |
| `ingestion/adapter.py` | `BookmakerInfo`, `Adapter`, `BatchBuilder`, `Item`, `Same` |
| `ingestion/semantics.py` | `SPORTS[sport]` (periods, units, overtime, draw) + `engine_market()` → scanner key. The ONLY place scanner keys are produced |
| `ingestion/store.py` | `OddsStore.apply/sources/changes` |
| `ingestion/bridge.py` | `export`, `one`, `explain`; rejection reasons |
| `ingestion/coverage.py`, `evidence.py` | live coverage (`ingest_status.json`) and recorded-data coverage (COVERAGE.md tables) |
| `ingestion/wire.py` | `respond(store, path, query)`, `serve(...)`, `RemoteAdapter` – the cross-process `/odds/v1` export |
| `ingestion/runtime.py` | `Runner`, `IngestProvider`, process-wide `STORE`, `write_status` |
| `ingestion/testkit.py` | `pump`, `prices`, `rival`, `surebets`, `recorded_problems` |
| `ingestion/transport/` | `http.PoliteHTTP` (rate limit, Retry-After, block pause, adaptive interval), `stomp` (SockJS + STOMP 1.2 codec), `socketio.parse_event`, `jsonpatch` (RFC 6901/6902) |
| `bookmakers/fortuna/` | reference adapter: `mapping.py`, `adapter.py` (native REST + STOMP), `hub_source.py` (browser collector exported over `/odds/v1`), tests, INTEGRATION.md, COVERAGE.md |

## Contract essentials (`surebet-odds/1`)

- `Fixture(id, name, sport_raw, confirmed_at, max_age, markets, sport, competition, competition_id, home, away,
  start, live, status, complete, declared_markets, observed_at, source_ts, url, score, clock, extra)`.
  Always sent whole. `id` = the bookmaker's own stable id. `sport_raw` = native sport id/name (always),
  `sport` = scanner sport or `None` (collected anyway, reported as `sport_unmapped`).
- `Market(id, name, selections, type_id, status, semantics, note, observed_at, source_ts, transport,
  confirmed_at, max_age, extra)`. `type_id` = native market-type code. `semantics=None` requires a `note`.
- `Selection(id, name, price, status, role, extra)`. `price` is `None` or `> 1`. `role` only with semantics.
- `Semantics(family, way, period, scope, unit, line, side)` — family `winner|double_chance|draw_no_bet|totals|
  handicap|btts`; `way` 2 or 3; `period` `match` or `half1`, `set1`, `period2`…; `scope` `regulation|overtime|na`;
  `unit` `goals|points|sets|games|maps`; roles per family in `contract.ROLES`.
- Time: `observed_at` = when we received it; `source_ts` = bookmaker's own timestamp if any;
  `confirmed_at` = last moment the source confirmed this state is current; `max_age` = seconds after
  `confirmed_at` during which the scanner may use the prices. The bridge stamps `Quote.expires =
  confirmed_at + max_age`; the engine drops expired quotes even from caches.
- `Health(usable, state, reasons, ttl)`: set `usable=False` whenever the adapter cannot vouch for its state
  (blocked, disconnected, resyncing, first pass unfinished). `ttl` = silence after which the store itself
  declares the source unusable.
- `Coverage(declared, pending, complete, gaps)`: `declared` = what the bookmaker's catalogue says exists
  (`sports`, `competitions`, `fixtures`, `markets`), `pending` = declared but not yet fetched, `complete` =
  discovery pass finished, `gaps` = every configured filter, cap or known blind spot, in words.
- Continuity is done for you by `BatchBuilder.build(items, health, coverage)`: first call = snapshot, then
  deltas (changed fixtures whole, `confirmed` heartbeats, `removed`). A lost content delta makes the store
  mark the source unusable until `Adapter.resync(source)` → next build is a snapshot.

## Adapter API

```python
class Adapter:
    info: BookmakerInfo
    def start(self) -> None            # start own threads; idempotent
    def stop(self) -> None
    def collect(self) -> Iterable[Batch]   # NON-BLOCKING; called every ~2 s by the scanner
    def resync(self, source: str) -> None  # next collect() must produce a snapshot for that source
    def ready(self, live: bool) -> bool    # first complete pass done (used by --once)
    def refresh(self, fixture_id: str) -> bool   # optional: re-fetch one fixture now (verify-before-alert)
    def boost(self, fixture_ids) -> None         # optional: prioritise these fixtures
    def status(self) -> dict                     # diagnostics for ingest_status.json (no secrets)
```

`surebet/bookmakers/<key>/__init__.py` defines `INFO` (must stay import-light: the registry imports it
whenever `surebet.arbitrage` loads). `adapter.py` defines `build() -> Adapter` reading `surebet.config`.
One source name per independent stream (e.g. `prematch`, `live`); each has its own builder, health, coverage.
If one fixture appears in two usable sources, LIVE wins, then the newer confirmation.

`Item.of(fx)` is fine for small states. For thousands of fixtures use `Item(id, Same(objects, values),
confirmed_at, make)` so unchanged fixtures are not rebuilt on every `collect()` (see Fortuna adapter).

## Choosing the deployment shape

### Native-first operating target

Mandatory for new integrations and reassessment of current integrations: **native-first, browser-last**.
The target is a standalone collector, operationally equivalent to TIPOS and native Fortuna, not identical
internal code. After documented bookmaker-specific configuration, startup is one command:

```bash
BOOKMAKERS=<key> python -m surebet.ingestion serve
```

It must automatically discover PREMATCH and LIVE sports, competitions and events; collect all accessible
markets, selections and prices; keep them current and recover on failure.
No manual navigation, extension, visible/headless browser, or mandatory browser session may be needed for
acquisition, startup or renewal. A command that secretly launches Chromium is browser-dependent.
Keep `surebet-odds/1`, standard `/odds/v1` export and automatic universal Odds Inspector compatibility.
An optional Inspector browser UI is a consumer, not a collection dependency.

Use the existing native REST/SignalR TIPOS reference (`feat/tipos-ingestion` at `f64d4b9`) and native
REST/SockJS/STOMP Fortuna (`wip/fortuna-native-snapshot-20261118` at `74538e5`) only after inspecting the
current branch/worktree and its INTEGRATION.md/VERIFICATION.md. These are evidence-backed examples, not
proof that every site exposes the same endpoints or meets every target: Fortuna's verified command still
needed `FORTUNA_LIVE=1`, and its measured LIVE coverage had gaps. The historical Python WS 403 did not
establish browser necessity; the precise cause of that rejection remains unknown.

### Required architecture decision record

Before choosing production acquisition, write in INTEGRATION.md “Prečo táto stratégia”:

- Legitimate native approaches investigated, with sources and outcomes from `discovery.md`: public or
  authorized REST, native WS and the actual supported protocols, catalogue/batch/snapshot/incremental
  endpoints, legitimate session requirements, native polling/hybrid and automated full discovery.
  Unsupported protocols are not a list of transports to try blindly.
- Confirmed technical/access limitations separately from hypotheses, unknowns and missing authorization.
  A browser capture proves what the browser received, not why a native client failed.
- Compare achievable coverage (PREMATCH/LIVE separately), freshness, reliability/recovery and operational
  complexity of the viable native options and any proposed browser exception. Include startup/renewal
  dependencies and automatic vs. manually opened-view scope.

Stop investigating demonstrably unavailable or unauthorized paths; record the evidence and prerequisite.
One failed native implementation does not rule out every legitimate native architecture. Conversely,
native-first never overrides the terminal access rules in `discovery.md`.

### Browser-dependent exception gate

Extensions, required browser sessions and headless automation are exceptions. **Before implementing or
adopting one**, provide the decision record above, identify the confirmed limitations that prevent the
native target, and explicitly state whether collection is comprehensive or limited to opened views.

If neither the native target nor a viable exception is available, report the missing prerequisite;
do not silently substitute a browser collector. Do not migrate existing browser integrations'
application code as a side effect of updating this skill.

### Place the chosen acquisition without changing the contract

| Situation | Shape |
|---|---|
| Native acquisition within the site's rules | Adapter's own threads; standalone `BOOKMAKERS=<key> python -m surebet.ingestion serve`, also usable in the scanner process |
| Native collection too heavy for the scanner host | Same collector on a second machine + `INGEST_REMOTE` (+ `INGEST_REMOTE_TOKEN` for non-loopback); remote does not mean browser-dependent |
| Browser-dependent exception | Collector owns acquisition, hosts `OddsStore` and mounts `/odds/v1/*` with `wire.respond`; scanner uses `INGEST_REMOTE=<key>=http://127.0.0.1:<port>`. Never poll a bespoke snapshot endpoint |

Remote mode has no `refresh`/`boost`; the send gate `INGEST_MAX_SEND_AGE_SEC` blocks alerts whose leg is
older than the limit. Placement does not change the acquisition classification or waive coverage gates.

**Existing external collector, who owns what.** Native `ingestion serve` already runs the ordinary
adapter through `runtime.Runner` and exports the shared store; do not add a hub/server for that case.
When an external feed/collector owns acquisition instead, translation native state → batches belongs to
the bookmaker package (`surebet/bookmakers/<key>/hub_source.py`: a source with `collect()`/`resync()` built on
`BatchBuilder`, plus an export object holding its own `OddsStore` and answering `wire.respond`). The
collector's existing HTTP server (feed package, dashboard) imports that module and routes
`GET /odds/v1/sources` and `/odds/v1/changes` to it — dependency direction feed package → bookmaker
package is the sanctioned one; the bookmaker package must not import the collector's server. On the
scanner side `adapter.build()` returns `wire.RemoteAdapter(INFO, <collector url>)` (default URL from an
existing config knob); it has no acquisition of its own. Examples: `bookmakers/fortuna/hub_source.py`
mounted by `fortuna_validation/web.py`; `bookmakers/tipsport/hub_source.py` mounted by
`tipsport_feed/receiver.py`.

## Wiring that already exists (do not re-implement)

- `BOOKMAKERS` in `.env` enables adapters; `main.build_providers` / `build_live_providers` create
  `IngestProvider`s. `INFO.replaces` switches off legacy sources of the same identity
  (`provider:<name>`, `ext:<book>`, `pulsescore:<book>`, `provider:tipsport-sk-live`).
- `arbitrage.BOOK_FAMILY` is filled from every `INFO.family`.
- `python -m surebet.tests` runs `tests.py` and `tests_*.py` of every bookmaker package automatically.
- New settings go to `surebet/config.py`, `surebet/web.py` `SETTINGS`/`SECRETS`, `.env.example`.
- The Odds Inspector (`python -m surebet.inspector`, on `feat/odds-inspector-history`) reads any `/odds/v1`
  export and opens a tab per `Batch.bookmaker` by itself; an adapter needs no inspector code, only the
  contract proof in `references/inspector.md`.
- A new scanner key (a market family the engine cannot compare yet) is a change to
  `ingestion/semantics.py` + `markets.py` + `arbitrage.required_outcomes` with its own tests — a separate,
  deliberate step, never a side effect of adding a bookmaker.
