# Produkčný graf — 11. 12. 2026

Graf postavený z vetvy `sync/production-20261211` na commite `248b38b8`:
strom = skutočne nasadené bajty z proxmox2 (mapa komponentov →
[../production-manifest.md](../production-manifest.md),
`deploy/production/manifest.json`) + zachované lokálne `.md`.
Nahrádza graf z [../graph-production-20261209/](../graph-production-20261209/README.md);
jeho textové mapy (architecture, entry-points, contracts, flows,
persistence-operations-testing, ownership-and-conflicts) ostávajú platným
popisom architektúry, revízie komponentov ber z manifestu.

## Čísla (overené `verify_graph.py`: ALL PASS)

| Metrika | 9. 12. | 11. 12. |
|---|---:|---:|
| Uzly | 15 172 | 15 375 |
| — code / rationale / concept | 11 575 / 3 495 / 102 | 11 740 / 3 537 / 98 |
| Hrany | 48 229 | 48 824 |
| — EXTRACTED / INFERRED | 91 % / 9 % | 44 224 / 4 600 (91 % / 9 %) |
| Code súbory | 513 | 521 |
| Komunity | 334 | 332 |
| Testovacie súbory v grafe | — | 212 |

Zdravie: 0 missing-endpoint; 3 818 dangling-endpoint a 65 self-loop hrán
(rovnaký druh obmedzenia AST extrakcie ako 9. 12.).

`verify_graph.py` kontroluje: graf je z aktuálneho kódu (žiadny ne-`.md` diff
od build commitu), sanitizáciu (0 fixture/testdata/gz/.omp uzlov), všetkých
6 adaptérov (+ DOXXbet, Bet365), ingestion core, Inspector, CDP gateway,
automat, collection guard, operátorský broker, monitor, arbitrage, matcher,
`deploy/install.sh`, definície `FortunaAdapter`/`NikeAdapter`/`TiposAdapter`/
`TipsportAdapter`/`OddsStore`/`merge_sources`/`Gateway`/`Hub`, reťaz
`main → scan_once → classify_opportunities`, importérov `store.py`.
Bez prípony `deploy/bin/surebetctl` a `surebet-release` AST neextrahuje —
čítaj ich priamo.

## Prestavba (offline, bez LLM, token cost 0)

```bash
PY=$(head -1 "$(which graphify)" | tr -d '#!')
"$PY" docs/graph-production-20261211/build_graph.py
"$PY" docs/graph-production-20261211/verify_graph.py
```

Commitované sú len `graphify-out/graph.json` a `GRAPH_REPORT.md`; AST cache
a sidecary ignoruje `.gitignore`. Root `graphify-out/` (git hook graphify)
je nesanitizovaný a necommituje sa.

## Dopytovanie

```bash
G=docs/graph-production-20261211/graphify-out/graph.json
graphify importers surebet/ingestion/contract.py --graph $G   # všetky adaptéry
graphify importers surebet/server/memory_monitor.py --graph $G # monitor + broker
graphify callers merge_sources --graph $G
graphify chain "surebet/main.py:main" classify_opportunities --graph $G
```
