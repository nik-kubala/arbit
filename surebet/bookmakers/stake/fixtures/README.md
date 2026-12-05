# Syntetická ponuka Stake – `prematch.json`

Ručný offline príklad natívnej štruktúry `fixtureList`/`slugFixture`. Zápasy, časy, ID a ceny sú vymyslené. Neobsahuje odpočutú reláciu ani odpoveď Stake. Tvar polí vychádza z `tools/bet365-cdp/stake.mjs` a archivovaných `surebettester/scripts/compare.js`, `surebettester/src/providers/browser/stake.js`.

`items[]` obsahuje katalóg bez cien, plné turnaje a kratší detail. Mapper číta `data.native=true`, `sport`, `path`, `tournament`, `fx`, `rows`, `light` a pri detaile `detail=true`; `started_at` je začiatok požiadavky, `captured_at` príjem. Výsledky sú pod `group → templates → markets → outcomes`. Produkčný automat navyše pripája generáciu plánu pred uploadom; samotný test mapovania bránu nepredstiera.

Sada zámerne obsahuje zhodný trh v dvoch skupinách, `setnr`, orientované hendikepy, celú aj štvrťovú čiaru, pozastavený trh a katalógový zápas bez cien. Testy mutujú túto sadu pre neúplné a oneskorené odpovede. Počty sú v [COVERAGE.md](../COVERAGE.md). Nie je to dôkaz úplnosti, dostupnosti živej schémy, priepustnosti ani pravidiel vyhodnotenia.