# SYNOTtip – správa o overení integrácie

[`synottip`](../../../surebet/bookmakers/synottip/) · `surebet-odds/1`

## Rozsah a vstupy

Vstupmi boli detaily PREMATCH z `tests.recorded()`. Kontrola zahŕňa dekódovanie stromu udalostí a vlastné
mapovanie SYNOTtipu vrátane rolí výberov.

## Spôsob objavovania

Katalóg, stránkovanie a filtrované aktualizácie sú opísané podľa `tipos.mjs` a `cdp_source.py`. Pri meraní sa
nevyžiadala žiadna stránka zo servera kancelárie.

## Spustené overenia

### Prehratie po reštarte

Izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára. Python 3.13, Node 22:

- `python -m unittest surebet.bookmakers.synottip.tests_replay_generation surebet.bookmakers.synottip.tests_capture_epoch`:
  Gateway → OddsStore → export, kontrola publikácie bez odoslania. Overené sú aj generácia 0, zámena epochy
  počas spracovania, rovnaký čas starej a novej odpovede, `IsLive`, obnova po strate delty a expirácia
  trhu pri čerstvej hlavičke zápasu.
- `node "$PYTHONPATH/tools/bet365-cdp/test-synottip-capture-epoch.mjs"`: syntetické odpovede CDP,
  skutočný plánovač, spoločný detail, front a gzip. Pri zmene plánu zostávajú pôvodné značky aj čas.

Pre túto zmenu nebežali HTTP, Chrome ani Inspector E2E. Nasledujúce výsledky sú východiskové.

### Východisková kontrola z 26. 12. 2026

Python 3.13 v izolovanom pracovnom adresári.

- `python -m surebet.ingestion evidence synottip`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- `check_integration.py --all`: kód 0 vrátane Inspectora E2E, 5 riadkov dôkazov pre SYNOTtip.
- `python -m surebet.bookmakers.synottip.tests`: 43 testov, kód 0 na Pythone 3.11, 3.13 a 3.15.
- Parita s `df07ced7`: pri pevných hodinách a zjednotení náhodných epoch sa zhodovali všetky polia
  5 zápasov, 417 trhov a 1 310 výberov. Obe cesty cez register vrátili rovnakých 15 dávok
  (snímka, delta, vynútená snímka pre každý detail).
- `test_started_suspended_and_removed_events_are_unusable` overuje cez `OddsStore` a export do výpočtu
  okamih štartu, `IsLive`, `Detail.State=3` s kladnými cenami a rozdiel medzi čiastkovým a úplným prechodom.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | Balík využíva vzdialený export Gateway. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Katalóg ani stránkovanie v Chrome nebežali. |
| Offline implementačná správnosť | OVERENÉ | Dekódovanie detailov, kontrakt a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Úplný prechod kategóriami ani oneskorenie detailov sa nemerali. |
| Reálny LIVE zber | NEPOUŽITÉ | Balík deklaruje `INFO.live=False`; in-play nie je súčasťou zberu. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Porovnať množinu ID a časy trhov po plnej a filtrovanej dávke. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py synottip`: **OK (kontrakt + Inspector E2E)**. Overený bol PREMATCH;
in-play zdroj balík nedeklaruje.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `Synottip`, rodina `Synottip`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Úplnosť jedného zápasu nevysvetľuje rozdiely medzi `GameIds` a `AvailableGames`. Na ich posúdenie treba
porovnať zoznam a detail v tom istom časovom okne.

## Obmedzenia a zostávajúca práca

Skontrolovať `test_filtered_pages_refresh_present_only_and_full_pass_still_removes` a
`test_valid_arbitrage_and_false_lookalikes` v `tests.py`. Kontrolu integrácie možno zopakovať z dočasného
adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" synottip --root "$PYTHONPATH"
```
