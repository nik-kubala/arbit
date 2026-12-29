# SYNOTtip – správa o overení integrácie

[`synottip`](../../../surebet/bookmakers/synottip/) · `surebet-odds/1`

## Rozsah a vstupy

Vstupmi boli detaily PREMATCH z `tests.recorded()`. Kontrola zahŕňa dekódovanie stromu udalostí a vlastné
mapovanie SYNOTtipu vrátane rolí výberov.

## Spôsob objavovania

Katalóg, stránkovanie a filtrované aktualizácie sú opísané podľa `tipos.mjs` a `cdp_source.py`. Pri meraní sa
nevyžiadala žiadna stránka zo servera kancelárie.

## Spustené overenia

### Poradie kategórií

`node "$PYTHONPATH/tools/bet365-cdp/test-tipos.mjs"`: `step()` nad 24 kategóriami, 29 strán na obeh.
Veľkosti dávok, prekryv, odpovede CDP aj potvrdenia brány sú syntetické. Granty zahŕňajú aj
úvodnú požiadavku, katalóg a vynútené detaily C4. Porovnanie s `d82f8d67`:

- Vstupné veky plných kôl 25–2 223 s, časy pokusov modelované osobitne (1 294 udalostí,
  1 235 grantov pri 0,528/s). Pôvodne mali štyri prioritné kategórie 135–136 nových plných kôl,
  ostatné nulu. Po úprave mali 50 a 15–16 kôl; všetky sa obnovili za 58,7 s. Najvyšší vek
  plného kola na konci klesol zo 4 562,0 na 151,5 s. Najdlhší odstup medzi novými plnými kolami
  prioritnej kategórie stúpol z 18,9 na 73,9 s. Všetkých 12 C4 v oboch behoch trvalo 1,9–3,8 s.
- Studený štart bez vložených časov (1 297 udalostí, 702 grantov pri 0,616/s). Po siedmich obehoch
  dostalo 12 kategórií prekryv. Zvyšných 12 malo na konci najstaršie plné kolo 850,6 → 90,9 s
  a najstarší začiatok posledného pokusu 852,3 → 92,5 s. Všetkých 7 C4 trvalo 1,6–3,2 s.

Čas C4 zahŕňa dobehnutie dávky. Vek kategórie nedokladá čerstvosť konkrétneho výberu.

### Prehratie po reštarte

Izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára. Python 3.13, Node 22:

- `python -m unittest surebet.bookmakers.synottip.tests_replay_generation surebet.bookmakers.synottip.tests_capture_epoch`:
  Gateway → OddsStore → export, kontrola publikácie bez odoslania. Overené sú aj generácia 0, zámena epochy
  počas spracovania, rovnaký čas starej a novej odpovede, `IsLive`, obnova po strate delty a expirácia
  trhu pri čerstvej hlavičke zápasu.
- `node "$PYTHONPATH/tools/bet365-cdp/test-synottip-capture-epoch.mjs"`: syntetické odpovede CDP,
  skutočný plánovač, spoločný detail, front a gzip. Pri zmene plánu zostávajú pôvodné značky aj čas.

### Plné pokusy v automate

Ten istý test Node ukazuje, že po zmene `GameIds` má lokálne prerušenie ďalšieho pokusu rovnaký
`state()` aj plán ako pred prerušením. V `full_attempts` sa `confirmed` zmení na `unfinished`.
Test zahŕňa oneskorené a cudzie potvrdenia, prerušenie pred prvou i poslednou stranou, 24 aktívnych
kategórií pri 21 vo F2, vyradenie a strop 64 záznamov. Sanitizovaný zoznam Tiposu (15 zápasov)
overuje spoločný formát; potvrdenie v teste je syntetické.

S F2 aj bez F2 je výslovná nula platná aj bez `EventTree`: pred presným potvrdením je pokus
`unknown`, po ňom `confirmed`. Prázdny strom bez počtu, nečitateľná obálka a rozpor v počtoch
medzi stranami zostávajú `unfinished`. Prehratie cez `CaptureSource` overilo obe cesty dekódovania.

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
