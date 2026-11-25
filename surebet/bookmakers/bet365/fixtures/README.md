# Bet365 – sanitizované natívne záznamy

Zdroj: používateľove HAR záznamy z 17. 11. 2026, uložené mimo repozitára v `/Users/nkubala/bookmaker-captures/365bet/`. Záznamy nepredstavujú úplnú ponuku webu.

- `live.json.gz`: `www.bet365.com-futbal-live.har`; futbalový LIVE prehľad a detail Singapur – Brazília, verejné natívne HTTP odpovede a prijaté cenové WS rámce.
- `hockey-live.json.gz`: `www.bet365.com-hokej.har`; športový katalóg, hokejové verejné snímky a InPlay ponuka. Alternatívne varianty sa zachovávajú tam, kde ich natívna odpoveď obsahuje; úplnosť detailu nie je doložená.
- `prematch.json.gz`: `PREMATCH aktualizácie a reload.har`; Wales – Portugal, opakovaný HTTP kupón a natívne PM snímky. Prirodzená cenová U aktualizácia PREMATCH nie je potvrdená. HTTP a WS ceny sa pri zhodných výberoch líšia.
- `hockey-catalogue.json.gz`: `Úplný katalóg hokeja.har`; menu súťaží vrátane virtuálneho hokeja, upcomingmatches, markets a changecompetition. Položka menu nie je dôkaz zozbieraných detailov celej súťaže.
- `hockey-live-deltas.json.gz`: 26 prijatých WS skupín `U/I/D` nad `InPlay` snímkou z `hockey-live.json.gz`. Obsahuje skutočné zmeny kurzov vrátane hokeja.
- `hockey-catalogue-deltas.json.gz`: 158 prijatých WS skupín nad `InPlay` snímkou z `hockey-catalogue.json.gz`. Obsahuje typované `U`, vloženie `FI;FI;`, zmeny kurzov a otvorenie výberov bez nového kurzu.

Gzip obsahuje JSON pole záznamov `type`, `at`, `page`, `path`, `pd`, `data`, prípadne lokálne `socket`. `ws_open` označuje iba pozorované vytvorenie konkrétneho socketu. HAR nedokladá všetky uzavretia; žiadne sme nedoplnili odhadom. `at` je pôvodný čas zachytenia, nie čas spracovania fixture.

Doplnkové delta záznamy majú len `type`, `at`, `data`. Používajú pôvodnú `InPlay F` z príslušného existujúceho súboru a ten istý fyzický socket; nejde o nové sieťové meranie ani dopĺňanie rámcov zo samostatných spojení.

Extrakcia zachováva verejné odpovede s natívnymi oddelovačmi, nie celé HAR požiadavky. Odstránené boli hlavičky, úplné query, odchádzajúce správy, session/config/chat kanály a grafy. Žiadne prihlasovacie ani osobné dáta nie sú potrebné na replay. Dekódovaný JSON prešiel kontrolou `capture_summary.py --strict` pred kompresiou; gzip sám nie je bezpečnostná kontrola. HTTP placeholdery a grafové body sa nepočítajú ako samostatné ponuky.

`tests.load()` číta tieto dáta. `tests.recorded()` naďalej používa pôvodné štyri súbory pre porovnateľné pokrytie; doplnkové delta okná prehrávajú `tests_zap.py` a `tests_hub.py`. Syntetické poruchy, arbitrážni súperi a posunutie času v testoch sú explicitná testovacia konštrukcia, nie dôkaz prirodzených PREMATCH zmien alebo produkčnej kapacity.
