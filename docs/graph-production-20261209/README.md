# Produkčný graf + index pre agentov — 9. 12. 2026

Kanonický strom: runtime `2abee9d5` + len-dokumentačná korekcia `d28d5c5`
(merge cf8aed4e inspector-live + 97023a90 automat-last-run; viď
`PRODUCTION_PINS.md`). Dôkaz len na čítanie: žiadna produkčná operácia,
žiadna prevádzka u stávkoviek, žiadna zmena UI. Existujúce dokumenty ostávajú
zachované; tento adresár pridáva overený kódový graf a prepojený index.

## Začni tu

| Čo potrebuješ | Čítaj |
|---|---|
| Kde čo súvisí / čo čo volá | `graphify-out/graph.json` (príkazy nižšie) |
| Prečo Scanner po 16:32 CET vrátil nulový export | Graf sa vzťahuje na predchádzajúcu revíziu. Podľa [produkčných pinov](../../PRODUCTION_PINS.md) otvor `surebet/ingestion/am01.py` v `352fcb08` a porovnaj `read.end`/`apply.end` s termínom **tej istej dávky**. Pre riadené zastavenie tejto revízie použi `deploy/scanner-quiesce-runbook.md`. |
| Ktoré funkcie sa zmenili pri nasadení Scannera | V dôkazovom adresári `surebet-scanner-evidence/production-reconcile-20261209/` je `scanner-352fcb08-ast.json`: `files` vymenúva 10 zmenených Python súborov, `nodes[].source_file` ukazuje zdrojovú cestu a `edges` väzby. Obsahuje aj nezmenené funkcie v týchto súboroch; presný patch dá `git diff 28829c3 352fcb08 -- surebet`. Nie je to graf ostatných nasadených procesov. |
| Mapa celého systému | [architecture.md](architecture.md) |
| Vstupné body → runtime procesy | [entry-points.md](entry-points.md) |
| Zdieľané kontrakty (`surebet-odds/1`, sémantika, čerstvosť) | [contracts.md](contracts.md) |
| Tok dát po nohách | [flows.md](flows.md) |
| Persistencia / prevádzka / testy | [persistence-operations-testing.md](persistence-operations-testing.md) |
| Kto čo vlastní; produkčné konflikty | [ownership-and-conflicts.md](ownership-and-conflicts.md) |
| Prestavba + vylúčenia | [build_graph.py](build_graph.py) + sekcia nižšie |

Hlboké dôkazy per stávkovka ostávajú tam, kde už sú:
`surebet/bookmakers/<key>/{INTEGRATION,COVERAGE,VERIFICATION}.md`,
`docs/remote-server-deployment.md`, `docs/odds-inspector.md`,
`docs/ingestion-architecture.md`. Tento index na ne odkazuje; nenahrádza ich
ani nepresúva.

## Artefakty grafu (commitované)

```
docs/graph-production-20261209/
├── README.md                     tento index
├── architecture.md               mapa systému
├── entry-points.md               procesy, moduly, porty, unity
├── contracts.md                  zdieľané kontrakty a invarianty
├── flows.md                      prematch/live toky dát po nohách
├── persistence-operations-testing.md
├── ownership-and-conflicts.md    vlastníci + konflikty PRODUCTION_PINS
├── verify_graph.py               offline kontroly traversálov (exit 0/1)
├── build_graph.py                deterministická prestavba
└── graphify-out/
    ├── graph.json                17,8 MB — graf (15 172 uzlov · 48 229 hrán)
    └── GRAPH_REPORT.md           generovaný audit report (čísla doslovne)
```

`graph.json` je dodávaný artefakt. 33 MB AST cache, analysis sidecary
a zastaraný root `graphify-out/` (postavený zo špinavého `72cdd8e`) **nie sú**
commitované. Voliteľná kompresia jedného súboru: `xz -9 graph.json` ≈ 0,9 MB.

## Prestavba (sanitizovaná, deterministická, offline)

```bash
# interpreter, ktorý vlastní `graphify` CLI (0.9.128):
PY=$(head -1 "$(which graphify)" | tr -d '#!')
"$PY" docs/graph-production-20261209/build_graph.py
# over traversály:
"$PY" docs/graph-production-20261209/verify_graph.py
```

Iba AST nad kódom (žiadne LLM, žiadna sieť, žiadny API kľúč, token cost 0).
Vylúčené: `**/fixtures/**`, `**/testdata/**`, `*.gz`, affiliate zip, `.omp/**`,
balíkové kópie rozšírení (`tipsport_feed/`, `bet365/`, `fortuna_feed/`
`chrome_extension/**`), `tools/bet365-cdp/shots/**`, tento docs adresár.
Root `extension/` (živé rozšírenie Bet365) a `tools/bet365-cdp` ostávajú vnútri.
Prestavba potrebuje sémantiku `force`: sanitizovaný graf je oprávnene menší
než zastaraný root graf, preto skript zapisuje s `force=True`.

## Dopytovanie grafu

```bash
G=docs/graph-production-20261209/graphify-out/graph.json
graphify def FortunaAdapter --graph $G
graphify callers merge_sources --graph $G
graphify chain "surebet/main.py:main" find_surebets --graph $G
graphify importers surebet/ingestion/store.py --graph $G
graphify outline surebet/bookmakers/fortuna/adapter.py --graph $G
graphify query "prematch adapters via cdp gateway to ingestion store" --graph $G
```

Overené čísla: 15 172 uzlov (11 575 code + 3 495 rationale + 102 concept),
48 229 hrán, 513 code súborov, 334 komunít, 91 % EXTRACTED / 9 % INFERRED.
Zdravie: 0 missing-endpoint hrán; ostáva 3 779 dangling-endpoint a 65 self-loop
hrán (viď Limity v architecture.md).

## Formulácia „šesť“

„Šesť“ znamená **šesť autorizovaných rate stropov** 20/20/10/10/10/10
(`surebet/source_budgets.json`, `surebet/rate_activation_tests.py:34`):
Fortuna, Niké, Tipos, SYNOTtip, Stake, Tipsport. **Nie** šesť balíkov:
register automaticky objaví **osem** balíkov stávkoviek (vrátane DOXXbet,
Bet365). Šablóna prematch zahŕňa 5 CDP lokalít (nike, doxxbet, tipsport,
synottip, stake) + 2 natívne (fortuna, tipos) + chance aux kanál — to je
spôsobilosť kódu/plánu, nie aktívna prevádzka. Zamýšľaná prevádzka je šesť
zdrojov; po guard STOPe 9. 12. 2026 boli všetky zberové unity zastavené.
Podrobne: [flows.md](flows.md).
