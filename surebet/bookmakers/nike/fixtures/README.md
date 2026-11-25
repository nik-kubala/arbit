Zaznamenané odpovede stávkovky pre offline testy. Pred pridaním súboru spusti
`python .omp/skills/bookmaker-integration/scripts/capture_summary.py <súbor> --strict` – záznam nesmie
obsahovať cookies, tokeny, session ani osobné údaje. Ku každému súboru sem napíš, kedy a ako vznikol.

- `prematch.json.gz` (18. 11. 2026, `www.nike.sk.har`): verejné JSON telá init katalógu
  a štyroch rozšírených detailov (HAR položky 114, 119, 124, 205; indexy od nuly). Zdroj: vetva
  `feat/nike-ingestion` (commitované súbory, bez necommitovaného WIP). Testy: `tests.py`, `tests_prematch.py`.

Súbory `live.json.gz` a `push.json` z tej vetvy nepatria do CDP cesty (PREMATCH only) a nie sú tu.
