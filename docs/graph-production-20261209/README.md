# Production graph + agent docs — 2026-12-09

Canonical tree: runtime `2abee9d5` + docs-only correction `d28d5c5`
(merge cf8aed4e inspector-live + 97023a90 automat-last-run; see
`PRODUCTION_PINS.md`). Read-only evidence: no production operation, no
bookmaker traffic, no UI change. Existing docs are preserved; this directory
adds a verified code graph and a linked agent index.

## Start here

| Need | Read |
|---|---|
| Where things connect / what calls what | `graphify-out/graph.json` (query commands below) |
| Whole-system map | [architecture.md](architecture.md) |
| Entry points → runtime processes | [entry-points.md](entry-points.md) |
| Shared contracts (`surebet-odds/1`, semantics, freshness) | [contracts.md](contracts.md) |
| Data flow per leg | [flows.md](flows.md) |
| Persistence / ops / testing | [persistence-operations-testing.md](persistence-operations-testing.md) |
| Who owns what; production conflicts | [ownership-and-conflicts.md](ownership-and-conflicts.md) |
| Rebuild + exclusions | [build_graph.py](build_graph.py) + section below |

Deep per-bookmaker evidence stays where it already lives:
`surebet/bookmakers/<key>/{INTEGRATION,COVERAGE,VERIFICATION}.md`,
`docs/remote-server-deployment.md`, `docs/odds-inspector.md`,
`docs/ingestion-architecture.md`. This index links to them; it does not
replace or move them.

## Graph artifacts (committed)

```
docs/graph-production-20261209/
├── README.md                     this index
├── architecture.md               system map
├── entry-points.md               processes, modules, ports, units
├── contracts.md                  shared contracts and invariants
├── flows.md                      prematch/live data flows per leg
├── persistence-operations-testing.md
├── ownership-and-conflicts.md    owners + PRODUCTION_PINS conflicts
├── verify_graph.py               offline traversal checks (exit 0/1)
├── build_graph.py                deterministic rebuild
└── graphify-out/
    ├── graph.json                17.8 MB — the graph (15,172 nodes · 48,229 edges)
    └── GRAPH_REPORT.md           generated audit report (numbers verbatim)
```

`graph.json` is the deliverable. The 33 MB AST cache, analysis sidecars and
the stale root `graphify-out/` (built from dirty `72cdd8e`) are **not**
committed. Optional single-file compression: `xz -9 graph.json` ≈ 0.9 MB.

## Rebuild (sanitized, deterministic, offline)

```bash
# interpreter that owns the `graphify` CLI (0.9.128):
PY=$(head -1 "$(which graphify)" | tr -d '#!')
"$PY" docs/graph-production-20261209/build_graph.py
# verify traversals:
"$PY" docs/graph-production-20261209/verify_graph.py
```

Code-only AST (no LLM, no network, no API keys, token cost 0). Excluded:
`**/fixtures/**`, `**/testdata/**`, `*.gz`, affiliate zip, `.omp/**`,
packaged extension copies (`tipsport_feed/`, `bet365/`, `fortuna_feed/`
`chrome_extension/**`), `tools/bet365-cdp/shots/**`, this docs directory.
Root `extension/` (live Bet365 extension) and `tools/bet365-cdp` stay in.
Rebuild needs `force` semantics: the sanitized graph is legitimately smaller
than the stale root graph, so the script writes with `force=True`.

## Query the graph

```bash
G=docs/graph-production-20261209/graphify-out/graph.json
graphify def FortunaAdapter --graph $G
graphify callers merge_sources --graph $G
graphify chain "surebet/main.py:main" find_surebets --graph $G
graphify importers surebet/ingestion/store.py --graph $G
graphify outline surebet/bookmakers/fortuna/adapter.py --graph $G
graphify query "prematch adapters via cdp gateway to ingestion store" --graph $G
```

Verified numbers: 15,172 nodes (11,575 code + 3,495 rationale + 102 concept),
48,229 edges, 513 code files, 334 communities, 91% EXTRACTED / 9% INFERRED.
Health: 0 missing-endpoint edges; 3,779 dangling-endpoint and 65 self-loop
edges remain (see Limitations in architecture.md).

## The six — wording

"Six" means **six authorized rate ceilings** 20/20/10/10/10/10
(`surebet/source_budgets.json`, `surebet/rate_activation_tests.py:34`):
Fortuna, Niké, Tipos, SYNOTtip, Stake, Tipsport. It does **not** mean six
packages: the registry auto-discovers **eight** bookmaker packages
(incl. DOXXbet, Bet365). Prematch runtime = 5 CDP sites (nike, doxxbet,
tipsport, synottip, stake) + 2 natives (fortuna, tipos) + chance aux channel.
