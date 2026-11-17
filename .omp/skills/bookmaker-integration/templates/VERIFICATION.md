# {{BOOKMAKER}} – správa o overení integrácie

<!-- Vyplň na konci práce. Každý riadok musí stáť na príkaze, ktorý si v tejto práci naozaj spustil,
     alebo na súbore v repozitári. Čo si nespustil, patrí do „Neoverené predpoklady“. Komentáre zmaž. -->

Dátum: {{DÁTUM}} · Adaptér: `surebet/bookmakers/{{KEY}}/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

<!-- Čo bolo zadané (stávkovka, web, zachytenia, poznámky k protokolu) a čo z toho sa použilo. -->

## Spôsob objavovania

<!-- autonómne (aké nástroje, proti čomu) / s pomocou používateľa (aké súbory). Čo sa NEDALO preskúmať a prečo. -->

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.{{KEY}}.tests` | | |
| `python -m surebet.tests` | 3.11 | |
| `python -m surebet.tests` | 3.14 | |
| `python -m surebet.ingestion evidence {{KEY}}` | | |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py {{KEY}}` | | |
| izolované demo (`README.md`) | | |

## Pokrytie

<!-- Jedna veta ku každému: objavovanie (deklarované vs. zozbierané), trhy (všetky / koľko so sémantikou),
     aktualizácie, obnova po výpadku, falošné arbitráže. Čísla sú v COVERAGE.md – tu len verdikt a odkaz. -->

## Neoverené predpoklady

<!-- Všetko, čo stojí na úsudku, nie na meraní: správanie skutočnej stránky, limity, úplnosť katalógu,
     vyhodnotenie trhov bez písomného dôkazu. Ku každému: ako by sa to overilo. -->

## Obmedzenia a zostávajúca práca

<!-- Konkrétne ďalšie kroky s príkazmi. Ak integrácia nie je pripravená na ostrú prevádzku, napíš to prvou vetou. -->
