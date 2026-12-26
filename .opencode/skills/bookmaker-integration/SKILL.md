---
name: bookmaker-integration
description: Use when adding or migrating a bookmaker, changing a PREMATCH HTTP or Chrome/CDP collector, analysing sanitized odds captures, or diagnosing missing markets, stale confirmations, integration gate failures or false arbitrage in surebet-scanner.
---

# Integrácia stávkovky

Zachovaj celú dostupnú ponuku a natívnu identitu. Do výpočtu pusti len trhy
s doloženou sémantikou a vyhodnotením. Základ sú `AGENTS.md`,
`surebet/bookmakers/AGENTS.md` a `docs/SHARED_CONTRACTS.md`.

## Postup

1. **Rozsah a dôkazy.** Uveď publikum (UI, agenti alebo oboje). Over vetvu,
   čistotu a základ `origin/main`; použi pridelený izolovaný worktree.
   Zisti `key`, identitu `bookmaker`, rodinu, existujúce zdroje, rozpočet
   a zákazy. Bez schváleného sieťového rozsahu pracuj iba offline. Žiadne
   obchádzanie odmietnutia, odblokovanie STOP, účty, stávky ani automatické
   prihlásenie. Do Git, výstupov a fixture súborov nepatria citlivé údaje ani HAR.
2. **Objavovanie.** Podľa [discovery](references/discovery.md) dolož katalóg,
   stránkovanie, detail, aktualizácie a obnovu. Ku každému záveru pridaj zdroj
   alebo označenie hypotézy. Každý režim meraj samostatne.
3. **Transport.** Porovnaj podporovaný HTTP, Chrome/CDP a hybrid podľa pokrytia,
   čerstvosti, stability a nárokov na prevádzku. Zapíš voľbu a riziká.
   Jedna stávkovka má jeden nezávislý rozpočet vrátane obnovy, vlastnú trasu,
   AdaptiveRate a perzistentný stav. Rešpektuj `Retry-After`, prerušenia
   a chýbajúcu povinnú trasu. [Rozhranie a príklady](references/architecture.md).
4. **Registrácia.** Pridaj iba `surebet/bookmakers/<key>/__init__.py:INFO`
   a `adapter.py:build()`. Nový zdroj začína vypnutý. Kľúče UI, proxy, účty
   a roly odvodzuj z registra. `INFO.live` vyjadruje schopnosť čítať kurzy
   počas zápasu. Reálne podávanie ostáva vypnuté. Zmena exekúcie vyžaduje
   aj `surebet/execution/AGENTS.md` a jeho bezpečnostné a formálne kontroly.
5. **Testy pred kódom.** `tests.recorded()` musí vrátiť neprázdne dvojice
   `(label, fixtures)`. Over počty, ID, stavy, časy, úplné dávky, delty, medzery,
   duplicity, oneskorenie, výpadok a resync. V `tests.run()` spusti aj skutočný
   výpočet platnej príležitosti a podobných nekompatibilných trhov. Pri migrácii
   porovnaj všetky polia voči zmrazenému základu. [Matica](references/testing.md).
6. **Mapovanie.** Bez overeného pravidla ponechaj `semantics=None`, `note`
   a dôkazy pre Review Queue. Nepoužívaj kľúče scanneru, `surebet.markets`,
   priame čítanie prostredia ani čas mapovania na potvrdenie kurzu.
   [Sémantika](references/semantics.md) a [pokrytie](references/coverage.md).
7. **Dokumenty.** Do `docs/bookmakers/<key>/` doplň `INTEGRATION.md`,
   `COVERAGE.md`, `VERIFICATION.md` podľa šablón vrátane všetkých nadpisov,
   aktuálnej tabuľky `evidence` a [kontroly Inspectora](references/inspector.md).
   Existujúcu trojicu vedľa adaptéra aktualizuj priamo; nemiešaj umiestnenia.
8. **Výsledok.** Hlás po slovensky vetvu, commit, príkazy, návratové kódy,
   merania, riziká a neoverené režimy. Oddeľ offline dôkazy od prevádzkovej
   pripravenosti, úplnosti a reálne nameranej čerstvosti.

## Príklad a kontrola

V koreni repozitára s aktívnym projektovým Pythonom, bez produkčnej konfigurácie:

```bash
export PYTHONPATH="$PWD"
scripts="$PWD/.opencode/skills/bookmaker-integration/scripts"
# Iba pri zakladaní nového balíka; pre Chrome vyber --mode cdp.
python "$scripts/scaffold.py" example --bookmaker ExampleSK --family Example --site https://example.invalid --mode native
cd "$(mktemp -d)"
# Po implementácii doplň dokumenty, najmä tabuľku evidence:
python -m surebet.bookmakers.example.tests
python -m surebet.ingestion evidence example
python "$scripts/check_integration.py" example
python "$scripts/check_integration.py" --all
python "$scripts/test_gate.py"  # pri úpravách šablón alebo kontrol
python -m surebet.tests
```

| Príznak | Kontrola |
|---|---|
| Chýba balík alebo `build()` | `python -m surebet.ingestion list`, dôvod v `registry.discovery_errors()`, samostatný checker. Oprav príčinu pred povolením. |
| Rozpor v pokrytí | Porovnaj pôvodné ID, počty, časy a verzie. Zastaranú tabuľku obnov až po vysvetlení rozdielu. |
| Cena prežila výpadok | `Health.usable=False`, TTL a resync; potvrď len presné výbery prijaté v úspešnej odpovedi. |
| E2E sa nespustilo | Zapíš `Inspector E2E: NOT PERFORMED`, príčinu a chýbajúci krok. Zopakuj s `--inspector <worktree>`. |

Samotné HTTP 200, ACK, registrácia, bežiaci proces ani rovnaká cena nedokazujú
úplnosť alebo zhodu vyhodnotenia. Chýbajúca bunka v čiastkovej odpovedi
neznamená odstránenie. Pri nejasnom stave zablokuj publikáciu.
