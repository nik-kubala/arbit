# Syntetické záznamy Stake

Tento adresár **neobsahuje reálne dáta stake.com**. Žiadne meranie ponuky sa v tejto práci nerobilo
(zákaz prevádzky na stake.com), takže nie je čo archivovať z reálneho behu.

`prematch.json` je ručne zostavená sada odovzdávok v presnom tvare, ktorý posiela zberač
`tools/bet365-cdp/stake.mjs` (`StakeCollector.gql` → `upload`):

```json
{"url": "https://stake.com/_api/v1/graphql", "host": "stake.com",
 "body": "<šport>|<kategória>/<turnaj>|l|f",
 "data": {"sport": "<šport>", "path": "<kategória>/<turnaj>", "light": true,
          "rows": <počet riadkov fixtureList pred filtrovaním zberača>,
          "fx": [{"slug": "…", "start": <ms>, "h": "<domáci>", "a": "<hostia>",
                  "m": [[<šablóna>, "<špecifikátory>", [[<extId výberu>, <kurz>], …]], …]}]},
 "captured_at": <s>, "via": null}
```

`rows` je surový počet riadkov odpovede `fixtureList` (limit 50). Plná snímka turnaja sa uzná za úplnú
len keď `rows < 50`, `rows == len(fx)`; inak sa zápasy nemažú.

Pokrýva všetky štyri športy, obe fázy (ľahký zoznam `|l`, plné kurzy `|f`) a všetky šablóny z
`KEEP` plus tri prípady, ktoré sa klasifikovať nesmú (`202` so `setnr=2`, šablóna `9`). Mená tímov,
slugs, časy a kurzy sú vymyslené; nič z toho nie je kurz stake.com.

Popis rozsahu a jeho limitov: `../COVERAGE.md`. Mapovanie trhov: `../INTEGRATION.md`.
