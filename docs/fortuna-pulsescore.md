# Fortuna(SK) cez PulseScore

Vetva `codex/fortuna-pulsescore`, pripravená 9. 11. 2026. Zmena nie je zapnutá na serveri.

Oficiálna dokumentácia: https://api.pulsescore.net/api/fortuna-sk/doc
Schéma: https://api.pulsescore.net/api/fortuna-sk/doc-json
API prefix: `https://api.pulsescore.net/api/fortuna-sk`. Ide o ifortuna.sk, nie českú alebo poľskú ponuku.
Používa existujúci `PULSESCORE_KEY` a samostatný limit stávkovky `fortuna-sk`.

## Aktivácia po schválení nasadenia

1. Nasadiť túto vetvu až po kontrole a výslovnom pokyne používateľa pre main. Server aktualizovať bežným postupom.
2. V paneli v Nastaveniach pridať `fortuna-sk` do existujúceho `PULSESCORE_BOOKS`, ostatné položky zachovať.
   Napríklad `ps3838,orbitxch,stake,fortuna-sk` (príklad, nie náhrada aktuálneho nastavenia).
3. `PULSESCORE_BOOKS_SPORTS` určuje športy aj ostatných dodatočných zdrojov. Na Fortuna sety musí obsahovať
   `volleyball`; na hokej `ice-hockey`. Existujúci `OFF_SPORTS` sa rešpektuje. Ostatné športy tento Fortuna adaptér
   zatiaľ ignoruje. LIVE sa nepridáva ani nezapína.
4. Po uložení/reštarte skontrolovať FortunaSK v zdrojoch a čerstvosť kurzov. Nie je potrebný nový token.

Po výbere `fortuna-sk` a pri dostupnom kľúči sa pre výpočty nepoužíva Fortuna z Chrome ani priamy Fortuna adaptér.
Identita ostáva `FortunaSK`, takže dva prenosy tej istej stávkovky nevytvoria falošný surebet. Rozšírenie môže ďalej
odosielať dáta Fortuny, scanner ich však v tomto režime nečíta. Niké a DOXXbet z rozšírenia zostávajú zapojené.
Kartu Fortuny možno po overení zdroja zatvoriť; ostatné karty sú potrebné ako doteraz.

Pri chybe API nie je automatický návrat na Chrome. Návrat: odstrániť iba `fortuna-sk` z `PULSESCORE_BOOKS`
a reštartovať scanner; pôvodné nastavenie rozšírenia/direct providera sa tým opäť použije.

## Podporované trhy

- Futbal: 1X2, dvojtip, góly .5, ázijský handicap .5, oba tímy dajú gól; 1X2 a góly 1. polčasu.
- Tenis: víťaz zápasu.
- Hokej: `REGULAR_TIME` -> `h2h_regtime`, `dc`, `rt_totals_*`, `rt_ah_*`;
  `FULL_TIME` (do rozhodnutia) -> `h2h`, `totals_*`, `ah_*`. Tretiny sa neporovnávajú.
- Volejbal: víťaz, `TOTAL_SETS` -> `sets_totals_*`, `SET_HANDICAP` -> `sets_ah_*`.
  Počet bodov a víťaz prvého setu sa nezamieňajú so zápasom ani počtom setov.
- LIVE, pozastavené trhy/výbery a zamknuté/neplatné kurzy sa ignorujú. Čas kurzu ostáva z API `updatedAt`.

## Overenie

Existujúci kľúč vrátil HTTP 200 pre všetky štyri športy. Následná obmedzená skúška adaptéra
(jedna strana na šport, najviac 30 zápasov, horizont 32 h) 9. 11. 2026 približne 11:46 Europe/Bratislava:

| Šport | Použiteľné zápasy | Kurzy |
|---|---:|---:|
| Futbal | 30 | 714 |
| Tenis | 20 | 40 |
| Hokej | 29 | 1030 |
| Volejbal | 14 | 102 |

Ide o skúšku prístupu a mapovania, nie úplný sken ponuky ani dôkaz vyššej rýchlosti/čerstvosti než vlastný zber.
Kľúč sa čítal z existujúceho lokálneho .env, nikam sa nekopíroval a nie je súčasťou zmien.

Prešli: `python -m unittest surebet.test_fortuna_pulsescore` (8 testov), `python -m surebet.tests`,
`python -m surebet.main --demo --once`. Testy pokrývajú oddelenie hokejových pravidiel, volejbalové sety/body,
neaktívne trhy, identitu stávkovky, správny endpoint a prepnutie providera bez duplicitnej Fortuny.
