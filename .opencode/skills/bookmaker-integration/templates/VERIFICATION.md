# {{BOOKMAKER}} – správa o overení integrácie

<!-- Vyplň na konci práce. Každý riadok musí stáť na príkaze, ktorý si v tejto práci naozaj spustil,
     alebo na súbore v repozitári. Čo si nespustil, patrí do „Neoverené predpoklady“. Komentáre zmaž. -->

Dátum: {{DÁTUM}} · Adaptér: `surebet/bookmakers/{{KEY}}/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

<!-- Čo bolo zadané (stávkovka, web, zachytenia, poznámky k protokolu) a čo z toho sa použilo. -->

## Spôsob objavovania

<!-- autonómne (aké nástroje, proti čomu) / s pomocou používateľa (aké súbory).
     Browser-assisted výskum vs. produkčná architektúra; čo sa NEDALO preskúmať a prečo.
     Reálne požiadavky: dátum a rozsah behu tejto stávkovky. -->

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.{{KEY}}.tests` | | |
| `python -m surebet.tests` | 3.11 | |
| `python -m surebet.tests` | 3.13 | |
| `python -m surebet.tests` | 3.15 | |
| `python -m surebet.ingestion evidence {{KEY}}` | | |
| `python .opencode/skills/bookmaker-integration/scripts/check_integration.py {{KEY}}` | | |
| `python .opencode/skills/bookmaker-integration/scripts/check_inspector.py {{KEY}} [--inspector <worktree>]` | | |
| izolované demo (`README.md`) | | |

## Pokrytie

<!-- Povinné samostatné verdikty podľa references/testing.md; nikdy nepredvyplň PASS.
     Prvých šesť riadkov: OVERENÉ / NEOVERENÉ / NESPLNENÉ / NEPOUŽITÉ (s dôvodom); posledný je zoznam.
     Chýbajúce pozorovanie je NEOVERENÉ; preukázané porušenie je NESPLNENÉ. Ku každému zdroj dôkazu,
     dátum, trvanie, konfigurácia, rozsah a medzery; čísla odkazuj do COVERAGE.md.
     Pri Chrome/CDP osobitne uveď rozsah a stav prevádzkového overenia.
     HTTP 200, handshake, subscription ACK alebo lokálny export nestačia na prevádzkovú úplnosť. -->

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | {{STAV}} | {{DÔKAZ}} |
| Browser-dependent prevádzková pripravenosť | {{STAV}} | {{DÔKAZ}} |
| Offline implementačná správnosť | {{STAV}} | {{DÔKAZ}} |
| Reálny PREMATCH zber | {{STAV}} | {{DÔKAZ}} |
| Reálny zber kurzov počas zápasu | {{STAV}} | {{DÔKAZ}} |
| Komplexné pokrytie dostupnej ponuky | {{STAV}} | {{DÔKAZ}} |
| Zostávajúce neoverené správanie | {{ZOZNAM_A_SPÔSOB_OVERENIA}} | {{ROZSAH_A_DOPAD}} |

<!-- Osobitne dolož aktualizácie, čerstvosť, obnovu a fail-closed, falošné arbitráže.
     Offline testy obnovy neprezentuj ako reálne overenie obnovy. Neotestované zostáva NEOVERENÉ. -->

## Kompatibilita s inšpektorom kurzov

<!-- Výsledok check_inspector.py (posledný riadok, poznámky) a ku každému bodu kontrolného zoznamu
     z references/inspector.md: overené (čím) / nepodporované (prečo) / neoverené. Bez inšpektora v tomto
     worktree napíš „Inspector E2E: NOT PERFORMED“ s dôvodom a príkazom, ktorým sa to dorobí.
     Režim PREMATCH/LIVE, ktorý stávkovka nemá alebo je blokovaný, uveď výslovne. -->

## Neoverené predpoklady

<!-- Všetko, čo stojí na úsudku, nie na meraní: správanie skutočnej stránky, limity, úplnosť katalógu,
     vyhodnotenie trhov bez písomného dôkazu. Ku každému: ako by sa to overilo. -->

## Obmedzenia a zostávajúca práca

<!-- Konkrétne ďalšie kroky s príkazmi. Ak integrácia nie je pripravená na ostrú prevádzku, napíš to prvou vetou. -->
