# Contracts — shared wire, semantics, freshness

Single source of truth in code; this file only points at it.

## Wire: `surebet-odds/1`

- `surebet/ingestion/contract.py`: `Batch`/`Fixture`/`Market`/`Selection`/
  `Health`, `SNAPSHOT` vs delta, `CLOCK_AHEAD_SEC`, `market_confirmed_at()` /
  `market_confirmation_trusted()`. Adapters emit batches; they never build
  `markets.py` keys (keys are born in `ingestion/semantics.py`).
- Transport: `ingestion/wire.py` (`RemoteAdapter`, `/odds/v1` client),
  `ingestion/publish.py` (NDJSON/delta export), `ingestion/locks.py`.
  Epoch/seq stay native per producer; producer availability is a separate
  layer — never synthetic batches.
- Store: `ingestion/store.py` `OddsStore.apply()` (L166) guards continuity:
  gap or silence ⇒ source unusable until a fresh snapshot (`Adapter.resync`).
  Per-market usability uses the market's own `confirmed_at` + effective TTL;
  fixture-level clocks must not tombstone fresh markets (see AGENTS.md
  continuity rule). The same store class runs in gateway, scanner runtime
  (`ingestion/runtime.py`, `IngestProvider` L186) and inspector (`hub.Lane`).

## Semantics

- `ingestion/semantics.py`: `Semantics`/`SPORTS` — a market gets meaning only
  with proven settlement rules; otherwise it carries `note` (collect all,
  classify few — never publish unconfirmed as verified).
- `surebet/markets.py`: key grammar (`h2h → home`, lines `.5` standalone,
  whole/quarter lines only via conservative pairs/axis covers).
- Settlement exceptions per bookmaker: `surebet/settlement_rules.py`
  (90 min vs extra time, sign/order, `REFERENCE_ONLY_BOOKS`, default `bet365`
  in `config.py:345`).
- Identity: `surebet/identity*.py` + `match_store.py` (verified registry).
  Scanner/inspector emit actionable tips only for verified identity;
  `matcher.merge_sources` (L1495) / `resolve` respect it. Global
  `BOOK_FAMILY` is never mutated by fleet merges (`inspector/fleet.py`).

## Freshness / publication

- `Quote.expires` always filters in `arbitrage._fresh`, even with age limit
  off; exact selection + price revalidation before alert; 15s/30s/300s
  freshness tiers (AGENTS.md). `ingestion/freshness.py` +
  `publication_freshness_tests.py` pin the behaviour.
- Rate budgets: `surebet/source_budgets.json` (schema
  `surebet-source-budgets/1`) + `bookmaker_config.py` 5-layer config
  (operator `bookmakers.json` → budgets → legacy env → secrets → runtime
  state). Six authorized ceilings 20/20/10/10/10/10; chance `denied_403`,
  bet365 `reference_only` (see flows.md). A ceiling is not an operating rate
  and never overrides a runtime ACCESS-STOP / 401 / 403 / 429 (fail-closed;
  only a human removes STOPPED, SYNOTtip `auth_required` needs operator).
