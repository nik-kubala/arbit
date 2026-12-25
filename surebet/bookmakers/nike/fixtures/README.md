Zaznamenané odpovede stávkovky pre offline testy. Pred pridaním súboru spusti
`python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <súbor> --strict` – záznam nesmie
obsahovať cookies, tokeny, session ani osobné údaje. Ku každému súboru sem napíš, kedy a ako vznikol.

- `prematch.json.gz` (18. 11. 2026, `www.nike.sk.har`): verejné JSON telá init katalógu
  a štyroch rozšírených detailov (HAR položky 114, 119, 124, 205; indexy od nuly). Zdroj: vetva
  `feat/nike-ingestion` (commitované súbory, bez necommitovaného WIP). Testy: `tests.py`, `tests_prematch.py`.
  `details[3]` (zápas `1015894699`) prišiel v boxe `superchance` s `special: true`, ktorý nesie **celý**
  zoznam trhov zápasu (`betCount` 92); jeho jediný variant je trh `5659` s `extras: ['SUPER_CHANCE']`.
  To je dôkaz pravidla „promo box nie je variant trhu“ (pozri `COVERAGE.md`, „Sémantika trhov“).
- `prematch-extra.json.gz` (1. 12. 2026, /odds/v1/changes snapshot 1796145279.0471754):
  sanitizované vzorky z `nike-market-fixtures-normalized.json` (57 dvojíc) doplnené o prvý použiteľný
  produkčný vzor z `market-inventory-production.json` pre typy bez normalizovaného záznamu; 12 zápasov,
  79 natívnych stávok, 6 športov (hokej/tenis/basketbal/hádzaná/volejbal/stolný tenis). Obsahuje len ID,
  header, tip/name/odds, betParams a čas – žiadne cookies/tokeny. Mapper z nich vyrobí 91 záznamov trhov
  (partícia dvojtipov): 76 klasifikovaných (vrátane 7 kompletných dvojtipov hokej/hádzaná), 5 surových
  neklasifikovaných `/double` (neúplná sada basketbalu bez „12“), 4 neklasifikované neisté 2H/Q4
  basketbalu a 6 neklasifikovaných počtových trhov volejbalu (zlatý set). Testy: `tests.py`
  (`test_extra_sports_*`). Nie je to raw vstupný orákul – je to reprezentatívna offline rekonštrukcia.


Súbory `live.json.gz` a `push.json` z tej vetvy nepatria do CDP cesty (PREMATCH only) a nie sú tu.
