# Syntetické záznamy Stake

Tento adresár **neobsahuje reálne dáta stake.com**. Žiadne meranie ponuky sa v tejto práci nerobilo
(zákaz prevádzky na stake.com), takže nie je čo archivovať z reálneho behu. `prematch.json` je ručne
zostavená sada odovzdávok v presnom tvare, ktorý posiela zberač `tools/bet365-cdp/stake.mjs`
(`StakeCollector.gql` → `upload`):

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

## Čo tento záznam dokazuje a čo nie

Dokazuje (a testy to tak používajú):

- prevod tvaru `{slug, start, h, a, m}` na kontrakt `surebet-odds/1` bez straty trhu či výberu
  (`test_recorded_is_valid_and_keeps_everything` – počty trhov a výberov sedia na surové riadky),
- správanie adaptéra a brány: najnovšie capture vyhráva, plná snímka nahrádza turnaj, ľahký katalóg
  nemaže, stránkovanie a jeho stropy, nečíselné `extId`, čerstvosť a pozastavené trhy,
- že pravidlá `mapping.RULES` sedia na tabuľku šablón zberača (`KEEP`),
- že fail-closed vetvy (neznáma šablóna, iná sada výberov, chýbajúca čiara, neznámy špecifikátor)
  nechajú trh v kontrakte s dôvodom, nie v tichu preč.

Nedokazuje (a nesmie sa tak citovať):

- že stake.com tie čísla šablón, špecifikátory a `extId` výberov naozaj posiela,
- význam šablóny: či `60` je 1. polčas, či `19`/`20` sú domáci/hostia, či `202` je víťaz setu,
  či `hcp=-1.5` je čiara domácich a či `412`/`410` sú vrátane predĺženia – to všetko tvrdí len legacy
  `surebet/providers/stake.py market_of` (NEOVERENÉ),
- koľko trhov ponuka má (menovateľ chýba), aké je reálne tempo, čerstvosť a správanie pri blokovaní,
- vyhodnotenie stávok (settlement) – profil pre Stake neexistuje.

Dôkaz o význame šablóny musí prísť z reálnej odpovede, ktorá obsahuje **mená**: `group.name`,
`templates{extId,name}` a `markets{specifiers,status,outcomes{extId,name,active,odds}}`. Skrátené telo
zberača tie mená zámerne zahadzuje, takže z dnešných záznamov sa klasifikácia rozšíriť nedá.

Popis rozsahu a jeho limitov: `../COVERAGE.md`. Mapovanie trhov: `../INTEGRATION.md`.
