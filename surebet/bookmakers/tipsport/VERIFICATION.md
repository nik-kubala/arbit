# Tipsport SK – správa o overení integrácie

Dátum: 16. 11. 2026 · Adaptér: `surebet/bookmakers/tipsport/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Zadané: stávkovka Tipsport SK (https://www.tipsport.sk), identita `TipsportSK`, rodina `Tipsport`, bez nových zachytení. Použité boli existujúce záznamy `surebet/tipsport_feed/fixtures/` (`entities_snapshot.json`, `odds_snapshot.json`, `updates_tezt.jsonl`, `live_capture_2026-11-05.jsonl`, `prematch/sports_tree_snapshot.json`, `prematch/top_matches_context.json`, `prematch/match_detail_8424987.json`, `prematch/offers/*.json`), balík `surebet/tipsport_feed/` (parser, receiver, hub, prematch), legacy provider `surebet/providers/tipsport_sk_live.py`, dokumenty `docs/tipsport-*.md` a read-only ref `origin/feat/tipsport-dashboard` (`git show`, nič sa nemergovalo).

## Spôsob objavovania

S pomocou používateľa: žiadna požiadavka na Tipsport nešla. Záznamy prešli tou istou cestou ako za behu v testoch (protokol 2 správ rozšírenia → `FeedReceiver` → `hub_source.HubSource` → kontrakt), takže testy overujú aj hub a parser, nie iba mapovanie. Čo sa nedalo preskúmať: živé chovanie stránky (limity, 401/403/429, WS handshake), ďalšie stránky predzápasovej ponuky, per-zápasové detailové kanály a merací režim kapacity.

## Spustené overenia

Rev. 23. 11. 2026 (rozšírenie klasifikácie) bežala na interprete worktree venv (3.15). Plnú sadu
`python -m surebet.tests` a druhý interpret spúšťa vedúci behu, nie táto revízia.

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.tipsport.tests` | 3.15 (worktree venv) | `TipsportSK adaptér: OK – 12 testov`, rc 0 |
| `python -m surebet.tests` | – | neopakované v tejto revízii (spúšťa vedúci); predchádzajúca revízia hlásila **rc 1** na cudzom `surebet/bookmakers/fortuna/tests_hub.py:128` |
| `python -m surebet.ingestion evidence tipsport` | 3.15 | 9 riadkov tabuľky + detaily záznamov, rc 0 (tabuľka je v `COVERAGE.md`) |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py tipsport` | 3.15 | `OK: surebet/bookmakers/tipsport passes the integration gate`, rc 0 |
| `check_inspector.py tipsport` (cez `check_integration.py`) | 3.15 | `OK: tipsport passes the Odds Inspector compatibility check (contract + inspector E2E)`, rc 0 |

Doplnkové moduly spustené samostatne (3.11 aj 3.14), aby bolo vidieť rozsah: `surebet.ingestion.tests` (`ingestion.tests: OK – 15 scenárov offline`), `surebet.bookmakers.fortuna.tests` (OK), `surebet.fortuna.tests` / `tests_prematch` / `tests_live` (OK), `surebet.fortuna_feed.tests` (`OK: fortuna_feed – 30 testov`), `surebet.tipsport_feed.tests`, `tests_live`, `tests_hub`, `tests_prematch` (všetky OK po úpravách modelu, feedu, prematch a receivera). Jediný padajúci modul je `surebet.bookmakers.fortuna.tests_hub`, a to aj s odstráneným balíkom Tipsport (overené kópiou `surebet/` v `/tmp` bez `bookmakers/tipsport`) – príčinou je nesúlad starého očakávania s aktuálnymi pravidlami `ingestion/semantics.py`, ktoré pre golden Fortuna zápas exportujú 14 trhov / 31 kurzov namiesto 1 / 3.

## Pokrytie

Objavovanie: LIVE deklaruje server 111 zápasov a zozbieraných je 68 exportovateľných; trhy sú čiastočné (2–6 z 44 deklarovaných na zápas) a `coverage.measure` to hlási. Trhy: 36 typov, 5 rodín pravidiel sémantiky (17 typov má význam), zvyšok sa zbiera bez porovnávania. Aktualizácie: verziovaný LE/LMEG prúd, duplicita a medzera majú testy. Obnova po výpadku: nová snímka, inak nepoužiteľný zdroj. Falošné arbitráže: pozastavená remíza, polčas vs. zápas, riadny čas vs. predĺženie a dvojcestný protihráč majú regresie. Čísla sú v `COVERAGE.md`.

## Kompatibilita s inšpektorom kurzov

`check_inspector.py tipsport` (spúšťa ho aj `check_integration.py`): posledný riadok
`OK: tipsport passes the Odds Inspector compatibility check (contract + inspector E2E)`, rc 0.
Kontrolný zoznam (references/inspector.md):

- **Kontrakt `surebet-odds/1`:** overené – `test_export_serves_the_contract` vystaví `/odds/v1/sources` a
  `/odds/v1/changes` (snapshot aj delta) a inšpektor si na tých istých dátach postaví dráhu.
- **LIVE režim:** podporovaný – knihy sa čítajú cez `/odds/v1`; kontinuita a čerstvosť sú na strane store.
- **PREMATCH režim:** nepodporované zámerne – predzápasový zdroj je vždy `usable=False`, do arbitráže
  nevstupuje (viď `COVERAGE.md`), takže inšpektor nemá čo zobraziť.
- **Natívne ID a provenance:** overené – `Fixture.id`/`Market.id`/`Selection.id` sú natívne, `Quote.trace`
  nesie `zdroj|trh|výber` (`test_equivalence_with_legacy_source`, `INTEGRATION.md`).
- **Presné mená účastníkov vs. prezývky:** overené – používa sa `nameFull` (celé mená), nikdy `oppName`.
- **Zápas bez kurzu / pozastavený trh:** overené – pozastavená remíza robí trh `SUSPENDED` a neexportuje
  sa (`test_valid_arbitrage_and_false_positives`).
- **Vlastné kurzy v procese vs. vzdialený export:** overené – `build()` vracia `RemoteAdapter` na `/odds/v1`
  toho istého receivera (`test_build_from_config`).

## Neoverené predpoklady

- **Správanie skutočnej stránky** (limity, 401/403/429, handshake WS, úplnosť LIVE snímky v čase) – overiť jedným meraným behom receivera s používateľovou kartou a porovnaním `countEventTables` proti tomu, čo LMEG naozaj posiela.
- **Futbalový 1X2 = 90 minút** – pravidlo je prevzaté z legacy providera, nie z pravidiel Tipsportu. Overiť citáciou pravidiel Tipsportu pre „Zápas“ a pohárové zápasy.
- **Dvojitá šanca a 1. polčas** – dôkaz je tvar dát (labely 10/12/02, `1.pol`); overiť tým istým spôsobom ako 1X2 a doplniť falošnú arbitráž proti zdroju s iným obdobím.
- **Identita zápasu naprieč PREMATCH→LIVE** – neoverené, či `matchId` ostáva; dnes to nič neovplyvňuje, lebo PREMATCH sa neporovnáva.
- **`countEventTables` ako počet trhov** – meria tabuľky, nie trhy (jedna tabuľka môže mať 1X2 aj dvojitú šancu); v hodnote `declared_markets` je to použitá aproximácia.
- **Miešanie predzápasových snímok** – novšia ponuka prepíše starší detail toho istého `eventId`; overiť, či je to pre budúce použitie správne, alebo má detail vyhrať.

## Obmedzenia a zostávajúca práca

Integrácia **nie je pripravená na ostrú prevádzku**: všetko je overené len na záznamoch z 5. 11. 2026 a proti skutočnej stránke nešla ani jedna požiadavka. Ďalšie kroky:

1. Opraviť cudzí padajúci test `surebet/bookmakers/fortuna/tests_hub.py:128` (očakáva 1 trh / 3 kurzy, súčasné `semantics.py` dávajú 14 / 31), inak `python -m surebet.tests` neskončí s 0. Tento balík to neovplyvňuje – padá aj bez neho.
2. Spustiť receiver s používateľovou kartou a zmerať skutočnú úplnosť LMEG snímky (podiel `countEventTables`), čím sa potvrdí alebo vyvráti medzera hlásená v `COVERAGE.md`.
3. Doplniť dôkazy pravidiel Tipsportu pre 1X2/DC/1. polčas (citácia pravidiel) a pre totaly, handicapy a sety, ak sa majú niekedy porovnávať.
4. Rozhodnúť o PREMATCH: potvrdiť kontinuitu predzápasových aktualizácií a 90-minútové pravidlo, až potom zdvihnúť `Health.usable`. Dovtedy sa snímky len zbierajú a merajú.
5. Overiť chovanie receivera pri 401/403/429 a pri odmietnutom WS (dnes len preberá stav z `tipsport_feed`).
