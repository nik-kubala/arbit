# Stake – správa o overení integrácie

5. 12. 2026 · PREMATCH · `surebet-odds/1`. Výsledky sú offline, nie potvrdenie ostrej prevádzky.

## Rozsah a vstupy

Technický referenčný zdroj: Mirov `src/providers/browser/stake.js` a `scripts/compare.js`; historická mapa `surebet/providers/stake.py`. Fixture `prematch.json` je syntetická. Samostatný historický archív `classification-input-Stake.ndjson` je normalizovaná ponuka, nie surová GraphQL odpoveď ani časová séria.

## Spôsob objavovania

Bez kontaktu so stávkovkou. Bežné športy zo siedmich doložených slugov, dynamický zoznam ešportov; dynamické turnaje po stránkach, zápasy po 50. Neznámy menovateľ športov, skupín či trhov sa nedopočítava. Nepredpokladáme funkčnosť sessionless Python HTTP ani užší endpoint pre výber.

## Spustené overenia

| Overenie | Pozorovaný výsledok |
|---|---|
| `python -m surebet.bookmakers.stake.tests` | 39 regresií: presná identita, nejednoznačná orientácia, duplicitné skupiny, separácia časov/poradia, čiastočné strany, suspendovanie, začiatok zápasu, arbitráž a jej falošné náprotivky. |
| `python -m surebet.tests` | Offline sada prešla v Pythone 3.11 aj 3.14. Izolované demo: 1 spárovaný zápas, 4,16 % pred kontrolou, 0 publikovaných, Telegram vypnutý. |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py stake --inspector .` | Brána prešla vrátane kontroly Inspector kontraktu a jeho E2E; tabuľka `evidence` nemala zastaraný riadok. |
| `python -m surebet.cdp_gateway.e2e --sites stake` | Samostatný skutočný Chrome s DNS na localhost → automat → Gateway → Inspector → scanner. Inspector 7 zápasov, scanner 6 udalostí; hlavička bez použiteľných trhov neprešla. Vynútený detail `47005898/47005898:mkt88000001/1`: `refreshed`, nová pečiatka aj konkrétna cena. Po simulovanej 403 stav `denied`, 0 ďalších požiadaviek na daný host v kontrolnom okne. |
| `python -m surebet.cdp_gateway.tests`, `python -m surebet.ingestion.tests_shared_contracts` a Wave 2B integračný test | Chýbajúci aj starý grant sa odmietajú, spracuje sa iba požadovaná aktívna noha. Samotné ACK bez nového pozorovania pri vynútenom overení tip nepotvrdí. Zmena ceny spôsobí nový prepočet, high ROI ide na kontrolu; príklad XLSX prešiel rozhraním Review Queue. |
| `node tools/bet365-cdp/test-stake-stop.mjs` | Reálny Chrome a nezávislé počítadlá na localhoste: rozbehnutá požiadavka, fronta, načítavanie stránky, otvorený WS, reštart, vypnutý štart, zmena generácie a výmena karty pod tým istým grantom. V **každom z 8 okien** počas ≥180 s po vypnutí: **0 HTTP požiadaviek a 0 WS rámcov**. Cudzia karta ostala otvorená, starý producent nemohol publikovať. |
| `node tools/bet365-cdp/test-proxy.mjs` | Chyba nastavenej proxy nemá priamy fallback. Proxy poverenia dostane len proxy challenge, nie autentifikačná výzva cieľovej stránky. Po odvolaní povolenia sa pozastavená požiadavka neodošle. |
| Spoločný HTTP rozpočet v tom istom Chrome E2E | Tri súbežné požiadavky časovača stránky dorazili 3/3; mock nameral medzi požiadavkami pozadia a API minimálny odstup 1,000 s pri limite 1/s. Meranie sa nevzťahuje na iné targety ani na produkciu. |

## Pokrytie

`python -m surebet.ingestion evidence stake`: 7 syntetických zápasov, 28 natívnych trhov, 64 výberov, 24 trhov s významom; 6 zápasov/23 trhov/52 výberov vstúpilo do výpočtu. Neznamená to 23 potvrdených zhodných settlementov. Podrobnosti: [COVERAGE.md](COVERAGE.md).

| Oblasť | Verdikt |
|---|---|
| Natívna prevádzková pripravenosť | Neoverená; klient bez prehliadača nie je súčasťou vetvy. |
| Prevádzková pripravenosť s prehliadačom | Neoverená na Stake; izolovaný prehliadač a rozhranie brány overené na localhoste. |
| Offline implementačná správnosť | Overená pre uvedené prípady a fixture, nie pre ľubovoľnú budúcu schému. |
| Reálny PREMATCH / LIVE | Nová verzia PREMATCH neaktivovaná; LIVE mimo rozsahu. |
| Komplexné pokrytie dostupnej ponuky | Neoverené. Sedem štartovacích športov, najviac 60 ešportov; query žiada do 150 šablón/skupinu, 40 inštancií/šablónu a 50 zápasov/stranu. `fixtureList(offset:)` na ďalších stranách potrebuje živý dôkaz; pri odmietnutí sa nič autoritatívne nemaže. |

**Replay pri rovnakom rozpočte 400 požiadaviek.** `node tools/bet365-cdp/stake-replay.mjs --prev <stake.mjs-z-d78cf49> --archive <classification-input-Stake.ndjson> --budget 400 --check`. Historické vstupy: 853 zápasov/178 turnajov, 606 zápasov s trhmi, 19 998 trhov, 91 231 výberov. Výstupy sú model, nie produkčné merania:

| Model | Objavovanie / plný / ľahký dotaz | Rôzne pozorované trhy | Výbery | Vek p50 / p95 medzi pozorovanými |
|---|---:|---:|---:|---:|
| Predchádzajúci | 12 / 12 / 376 | 8 919 | 40 508 | 321 / 327 s |
| Nový | 24 / 376 / 0 | 19 998 | 91 231 | 68 / 434 s |

Vyšší p95 je dôležitý: pri danom rozpočte neboli všetky trhy v 300 s. Predchádzajúce percentily nezahŕňajú trhy, ktoré plán vôbec nepozoroval. Archív nemá časové zmeny cien ani signál prekrytia a príležitostí; replay nezmeral presnosť tipov či latenciu C4. V jednom procese trval výpočet približne 0,3 s na variant; kumulatívna pamäť Node sa nedá vydávať za samostatný RSS zberača, produkčné CPU/RAM ani prenos nie sú zmerané.

## Kompatibilita s inšpektorom kurzov

Overená v tom istom worktree cez `--inspector .` aj skutočným lokálnym Chrome E2E uvedeným vyššie. Rozhranie `/api/ops` prevzalo `Stake PREMATCH`; kvalita ponuky používa vlastný čas trhu, nie čas hlavičky zápasu. Panel rozlíšil potvrdený STOP, neúplný STOP a vypnutý plán bez potvrdenia vlastníka.

## Neoverené predpoklady

Živé schémy, country/locale, kompresia konkrétnych operácií a dĺžka relácie bez prihlásenia neboli v tejto zmene skúšané. Pre schválené živé okno: porovnať natívne identity detailu a stránky, skontrolovať capy skupín/šablón a počty oproti deklarovaným počtom. Settlement overiť písomnými pravidlami Stake; podobná cena ani známy názov nie sú dôkazom. Žiadny trhový odkaz, prefill ani LIVE.

## Obmedzenia a zostávajúca práca

Nenasadzovať samostatne. Spojiť vetvy Stake, SYNOTtip a Tipsport nad spoločným základom, skontrolovať spoločné konfigurácie a testovať ich súčasne. Pred aktiváciou samostatný súhlas pre trasu a tempo, preukázaný STOP, nulový prenos vypnutého zdroja a kontrola zdravia ostatných služieb. Zachovať trvalé zákazy, naučené tempo aj rezervu; žiadaných 10/s nie je povolenie zvýšiť efektívny strop 1/s.