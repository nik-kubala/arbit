# Architecture — canonical production tree `d28d5c5` (runtime `2abee9d5`)

Merge of inspector-live `cf8aed4e` + automat-last-run `97023a90`
(merge-base `c476e06f`, disjoint files, no synthetic bytes — `PRODUCTION_PINS.md`).
Correction `d28d5c5` is docs-only (pins wording). Diag88 binds target inactive
roots (290a769d / e5ae4804) on no import path — proven **not executed**;
gateway executed bd2dc7ed and automat executed 97023a90. Configured source
equals last-run effective source for every unit; only ExecStart interpreter
pins lag. See ownership doc.

## System map

```
PREMATCH collection (collect all, classify few)
  natives (own processes, /odds/v1 export)
    Fortuna   surebet-server-fortuna  :8770  surebet.ingestion serve (BOOKMAKERS=fortuna)
    Tipos     surebet-server-tipos    :8772  surebet.ingestion serve (BOOKMAKERS=tipos)
  CDP (browser automat → gateway :8780 → /odds/v1)
    automat@prematch  node tools/bet365-cdp/main.mjs (+stake.mjs, tipos.mjs, …)
    gateway           surebet.cdp_gateway serve   KNOWN_SITES=nike,doxxbet,tipsport,synottip,stake
                      AUX chance.sk → chance channel of tipsport (not a site)
    Tipsport LIVE     tipsport-receiver :8765 (surebet.tipsport_feed) — disabled at snapshot

Shared core (one contract, three independent stores)
  surebet/ingestion/  contract.py surebet-odds/1 · store.OddsStore (continuity)
                      bridge.py Semantics→markets keys · runtime.IngestProvider
                      registry.py auto-discovers surebet/bookmakers/*
  scanner process     OddStore (remote) → bridge.export → matcher.merge_sources
                      → arbitrage.find_surebets → publication guard → Telegram/panel
  inspector process   own OddsStore per lane (hub.Lane) → tracker/history SQLite
                      → arb search (arb.py) → SSE UI :8790
  gateway process     own OddsStore → /odds/v1/{snapshot,changes} for scanner+inspector

Matching/arbitrage core
  surebet/models.py Event/Quote · markets.py key grammar · ingestion/semantics.py SPORTS
  surebet/matcher.py merge_sources/resolve · arbitrage.py find_surebets/family guard
  surebet/identity*.py + match_store.py verified identity (no actionable tip without it)
```

Key invariant (AGENTS.md): each process ingests `/odds/v1/changes` into its
**own** `OddsStore`; a store bug must be checked in gateway, scanner runtime
and inspector hub — fixing one delta does not fix the other two.

## Graph evidence

Built 2026-12-09 from commit `2abee9d5`, code-only AST, 513 code files:
**15,172 nodes · 48,229 edges · 334 communities** (graph.json:
`directed:false, multigraph:false`). Extraction 91% EXTRACTED / 9% INFERRED,
token cost 0. God nodes: `Event` 454, `Fixture` 276, `OddsStore` 259,
`Quote` 249, `ArbHistory` 195, `run()` 163, `Health` 159, `MatchStore` 157.

Per-package node counts (source_file prefix):
fortuna 308/6 files, nike 306/7, tipos 380/6, synottip 395/13, stake 167/5,
tipsport 589/15, doxxbet 117/5, bet365 300/13; ingestion 902, inspector 2277,
cdp_gateway 339, tools/bet365-cdp 1202, root extension/ 241.

Representative verified traversals (see `verify_graph.py`):
`def FortunaAdapter → surebet/bookmakers/fortuna/adapter.py:75`;
`chain main.main → scan_once → classify_opportunities → find_surebets`;
`callers merge_sources` (30+ sites incl. fortuna/nike tests);
`importers surebet/ingestion/store.py` (all adapter test modules + hub_source);
`explain OddsStore` (259 connections). Import cycles found: 4 (all length 2;
e.g. `ingestion/coverage ↔ ingestion/store` — known, tolerated).

## Limitations (read before citing the graph)

- **Dynamic dispatch is not an AST edge.** `registry.py` imports adapters by
  string (`importlib.import_module(f"{PACKAGE}.{mod.name}")`); gateway site
  routing (`KNOWN_SITES`, `NATIVE`, `AUX`) and `deploy/automat/prematch.json`
  site lists are strings/constants. "Which sites run under prematch" must be
  cited from those lines, not from graph paths. `chain FortunaAdapter →
  OddsStore` correctly returns *no path* (native adapter → store is via the
  serve/batch contract, not a direct call).
- **Markdown is not semantically extracted** (code-only build). Per-adapter
  `INTEGRATION.md`/`COVERAGE.md` routing rationale lives outside the graph.
- **systemd units are unclassified** by Graphify detect (`.service` ∉ code/doc
  extensions). ExecStart module entry points are in the graph as `.py`; the
  unit→module→sites linkage is documented in entry-points.md, not graphed.
- **Health warnings:** 3,779 dangling-endpoint edges (callees with no node,
  mostly stdlib/external), 65 self-loops, ~3.7k same-endpoint collapsed
  edges (undirected storage merges parallel relations). `graph.json` is
  post-build; raw producer loss is larger. Do not cite edge counts as call
  counts.
- **Excluded by design:** fixtures/testdata payloads, packaged extension
  copies, `.omp` agent scaffolding, shots. Cited fixture evidence stays on
  disk; the graph proves structure, not recorded prices.
