# Fortuna – správa o overení integrácie

Dátum: 17. 11. 2026 (doplnené po diagnóze reálneho behu v procese a oprave plánovača, účtovania pokrytia a LIVE zdravia; vetva `feat/fortuna-ingestion-fix`) · Adaptér: `surebet/bookmakers/fortuna/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Overuje sa port Fortuny z vetvy `feat/fortuna-complete` @ 9dd4b90 na adaptér nad kontraktom `surebet-odds/1`, rozšírenie o pravidlá produkčného providera `surebet/providers/fortuna.py` a dokumentácia (`INTEGRATION.md`, `COVERAGE.md`). Vstupy: kód adaptéra (`surebet/bookmakers/fortuna/{__init__,mapping,adapter,hub_source,tests,tests_hub}.py`), natívne balíky (`surebet/fortuna/*`), zberná vrstva (`surebet/ingestion/*`), hub/receiver (`surebet/fortuna_feed/*`), konfigurácia (`surebet/config.py`), záznamy vo `surebet/fortuna/fixtures/` (golden detail 1 706 trhov / 2 796 výsledkov, overview dávky, dve WS session) a architektúra (`docs/ingestion-architecture.md`). Žiadny nový zber z reálnej stránky.

## Spôsob objavovania

Autonómne, čítaním kódu, záznamov a dokumentácie a spúšťaním výhradne offline/localhost príkazov. Protokol a limity boli prevzaté z kódu (`ingestion/transport/http.py`, `fortuna/live.py`, `fortuna/prematch.py`) a z lokálnych záznamov, nie z reálnej premávky. Čo sa NEDALO preskúmať: žiadny prístup k reálnej Fortune (pravidlo repozitára zakazuje sieť na stávkovku bez súhlasu), preto správanie skutočnej stránky, jej limity a kapacita zostávajú na ručnom overení.

## Diagnóza reálneho behu a opravy (17. 11. 2026)

Vstup bez novej premávky na Fortunu: `ingest_status.json` používateľovho behu v procese (`BOOKMAKERS=fortuna`, `FORTUNA_LIVE=1`) a lokálne API bežiaceho inšpektora (127.0.0.1:8790). Príčiny a opravy sú v `INTEGRATION.md`, „Diagnóza reálneho behu“; čísla behu v `COVERAGE.md`, „Čerstvosť a obnova“.

| Nález | Dôkaz | Oprava |
|---|---|---|
| LIVE: handshake WS z Pythonu odmietnutý HTTP 403, runtime sa zastavil | `last_error WebSocketBadStatusException: HTTP 403`, `terminal_reason ws_http_403`, `synced 0 / tracked 178` | neobchádza sa; zdravie teraz `blocked` s dôvodom (predtým skryté za „LIVE runtime nebeží“); LIVE cez browser zber |
| obnova zoznamov vyhladovala detaily | 118 zo 119 požiadaviek poslednej minúty = `matches`; kolo 8: 153 štruktúrnych z 242 | objavovanie vs. obnova podľa TTL, odklad + žetóny (`prematch.py`) |
| deklarované „trhy“ = počet zápasov | `totalMarketCount` je 0/1; deklarované 1 996 = zápasy 1 996 | `declared["markets"]`/`declared_markets` odstránené |
| menovateľ športov/súťaží s LIVE ponukou | 188 zápasov `other_kind` mimo PREMATCH kanála | menovateľ zo známych PREMATCH zápasov |
| „~11 913 zmien/min“ | Fortuna 95,5/min (184 `event_new`, 4 `event_start`, 3 `event_removed`, 0 pohybov kurzu za 120 s); zvyšok globálneho feedu je TIPOS LIVE | žiadna (nie je to chyba Fortuny) |

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `venv/bin/python -m surebet.tests` (spúšťa aj `ingestion.tests`, `bookmakers.*.tests*`, `fortuna.tests*`, `fortuna_feed.tests`) | 3.11.15 aj 3.14.9 | `Všetky testy prešli ✅`, rc 0 (oba, po opravách 17. 11.) |
| `venv/bin/python -m surebet.fortuna_validation.tests` | 3.11.15 aj 3.14.9 | `Fortuna validation: všetky offline regresie prešli`, rc 0 (oba) |
| `venv/bin/python -m surebet.inspector.tests` | 3.11.15 aj 3.14.9 | `inspector: OK`, rc 0 (oba) |
| `venv/bin/python -m surebet.fortuna.tests_prematch` | 3.14.9 | `tests_prematch: OK – 26 scenárov offline`, rc 0; nové `test_structure_refresh_does_not_starve_markets` a `test_ttl_refresh_waits_behind_due_markets_until_defer` na pôvodnom kóde (`git archive HEAD`) zlyhajú |
| `venv/bin/python -m surebet.bookmakers.fortuna.tests_hub` | 3.14.9 | `OK: fortuna hub export – 10 testov`, rc 0 |
| `PYTHONPATH=<repo> <venv s playwright>/bin/python -m surebet.fortuna_feed.e2e --collector-only` (Chromium iba proti localhost mocku) | 3.14 | `Fortuna collector E2E: PASS; … golden1706/2796, LIVE41 zo zberového WS, … PREMATCH/LIVE export; iba localhost`, 141,7 s, rc 0 (pred opravami 17. 11.; rozšírenie ani hub sa nemenili) |
| `PYTHONPATH=<repo> <venv s playwright>/bin/python -m surebet.fortuna_feed.e2e` (celé, iba localhost) | 3.14 | `Fortuna extension Chrome E2E: PASS; 38 športov, …; iba localhost`, 193,4 s, rc 0 (pred opravami 17. 11.) |
| `venv/bin/python -m surebet.bookmakers.fortuna.tests` | 3.11.15 aj 3.14.9 | `… testy prešli – OK; recorded() pokrýva 15 zachytení`, rc 0 — obsahuje zhodu s dvomi orákulami (referenčná `fortuna/normalize.py`, produkčný `providers/fortuna.py`) na všetkých záznamoch |
| `node surebet/fortuna_feed/chrome_extension/selftest.mjs` | Node | `OK: 47 behavior scénarov`, rc 0 (rozšírenie nezmenené) |
| izolované demo `surebet.main --demo --once` (dočasný adresár, `PYTHONPATH`, prázdne štyri `TELEGRAM_*` podľa README) | 3.11.15 aj 3.14.9 | `Zápasov: 4, surebetov: 4, nových správ: 4`, rc 0 (oba, po opravách) |
| jednorazový loopback test: `/odds/v1` server so zaznamenanými LIVE zápasmi (Tipsport + zrkadlo ×1,25 ako FortunaSK), scanner `--live-once` s `BOOKMAKERS=fortuna,tipsport` a `INGEST_REMOTE` na loopback | 3.11 | `LIVE Zápasov: 11, surebetov: 12`, rc 0 (pred opravami 17. 11.) |
| `venv/bin/python -m surebet.ingestion evidence fortuna` | 3.14.9 | 15 riadkov tabuľky, zhodné s `COVERAGE.md`, rc 0 |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py fortuna` | 3.14.9 | `OK: surebet/bookmakers/fortuna passes the integration gate …`, `evidence rows: 15, stale: 0`, rc 0 |
| lokálny smoke (iba localhost): `fortuna/devmock` HTTP (zápasy o 30 min) + WS server, ktorý handshake odmietne 403; `surebet.ingestion serve --port 8781` s `BOOKMAKERS=fortuna FORTUNA_LIVE=1 FORTUNA_MIN_INTERVAL=0.05`; `surebet.inspector --only-export --export http://127.0.0.1:8781` | 3.14.9 | `/api/diag?bk=FortunaSK`: PREMATCH `ok`, zozbierané = deklarované {športy 1, súťaže 9, zápasy 59}, čaká 0, `discovery_complete true`, expirované 0, problémy []; LIVE nepoužiteľný s problémami `WS spojenie bolo zastavené (ws_http_403)`, `posledná chyba: WebSocketBadStatusException: HTTP 403`. Feed za ~5,5 min: 59× `event_new` + udalosti zdroja, 455 dávok delta bez jediného falošného záznamu zmeny |
| simulácia plánovača (jednorazový skript, `PrematchEngine` s falošným HTTP, 1 926 zápasov, 360 turnajov, 2 req/s) | 3.14.9 | A (2 h, štarty 3–96 h): štruktúra 2 944 → 2 114 požiadaviek (−28 %), prvý prechod 1 380 → 1 200 s, expirované pri t=1 260 s 423 → 197, ustálene 0 (max 15 → 1). B (3 h, 20 % zápasov 0,3–6 h): štruktúra 4 569 → 3 061 (−33 %), prvý prechod 1 380 → 1 200 s, ustálené expirované medián 92 → 90 (max 200 → 189) = strop kapacity 2 req/s |
| lokálne meranie veľkosti dávok: `tests_hub.Wire` + `tests_hub._golden_hub` + `contract.to_json` | 3.11 | snapshot `1455614` B, prázdna delta `425` B (PREMATCH) / `437`/`431` B (LIVE), rc 0 |

## Pokrytie

- **Objavovanie:** deklarovaný rozsah sa porovnáva so zozbieraným cez `Coverage`/`coverage.measure`; proti reálnej ponuke je bez nezávislého menovateľa NEOVERENÉ (detaily v `COVERAGE.md`).
- **Trhy:** zbierajú sa všetky trhy a výsledky, ktoré parser pozná; `Semantics` má 5 hokejových typov, 10 futbalových typov prenesených z produkčného providera (vyhodnotenie neoverené) a pravidlá podľa presného názvu (`COVERAGE.md`, „Sémantika trhov“). Hokejové handicapy `0w-04`/`0w-0e` zámerne bez sémantiky – produkčné pravidlo na reálnych dátach nikdy nezabralo.
- **Aktualizácie:** PREMATCH detail je autoritatívna plná náhrada, prehľad doplnkový kanál; LIVE WS náhrada celého trhu s oknom a AMBIGUOUS blokovaním (`INTEGRATION.md`, „Úvodný stav a priebežné aktualizácie“).
- **Obnova po výpadku:** `Health.usable=False` pri mŕtvom vlákne, HTTP pauze (401/403/429) a terminálnom WS; strata kontinuity (`epoch`/`after`) vyžaduje novú snímku (testy vymenované v `COVERAGE.md`, „Čerstvosť a obnova“).
- **Falošné arbitráže:** trh bez doloženého významu sa neporovná, dva trhy s rovnakým kľúčom sa vyradia oba (`duplicate_key`); dôkaz je v `bridge.py` a v testoch `bookmakers/fortuna/tests.py`.

## Neoverené predpoklady

- **Správanie reálnej stránky a limity po opravách** – po opravách nešla na Fortunu žiadna požiadavka. Overenie: nový beh v procese a porovnanie `python -m surebet.ingestion status` / inšpektora s diagnózou 17. 11.; probe `python -m surebet.fortuna.probe r1/r5/r9/r10` (spúšťa človek, mimo bežiaceho scannera, pri 403/429 okamžitý koniec) a tieňový beh `r7` so scannerom a prázdnymi `TELEGRAM_*`.
- **Chromium E2E browser zberu** – výsledok lokálneho behu proti mocku je v tabuľke vyššie; reálny beh browser zberu existuje z 15. 11. 2026 (`docs/fortuna-spustenie.md` §13), nie po týchto opravách.
- **Natívny LIVE** – reálne odmietnutý (HTTP 403 na handshake WS); presné pravidlo Cloudflare/servera sa offline dokázať nedá. Natívny PREMATCH po oprave plánovača: čerstvosť a podiel expirovaných zápasov sú zo simulácie, nie z reálneho behu (NEOVERENÉ).
- **Význam neklasifikovaných trhov** (presný výsledok, hráčske trhy, handicap `0w-04`, rozdiel `fixturesCount`/outrighty) stojí na úsudku; overil by ho nový HAR z reálnej stránky a nové pravidlá + testy (probe R4).
- **Plošná úplnosť katalógu** – `complete=True` tvrdí len dokončený prechod tým, čo sa objaviť dalo; nezávislý menovateľ neexistuje.
- **Vzdialený režim nemá `refresh`/`boost`** – platí preň len `INGEST_MAX_SEND_AGE_SEC`.

## Obmedzenia a zostávajúca práca

**Integrácia nie je pripravená na ostrú prevádzku, kým sa neoverí proti reálnej stránke.** Offline suity, demo a loopback beh scannera sú hotové (tabuľka vyššie). Zostáva:

1. Nový natívny PREMATCH beh po oprave (`BOOKMAKERS=fortuna`, `FORTUNA_LIVE=0`) a porovnanie pokrytia/čerstvosti s diagnózou; LIVE cez browser zber (`python -m surebet.fortuna_validation --port 8768 …` + rozšírenie, export zapnutý v paneli, `INGEST_REMOTE=fortuna=http://127.0.0.1:8768`) – oboje spúšťa človek so súhlasom.
2. Ručné overenie kapacity (mimo bežiaceho scannera): probe `r9` (súbežnosť REST) → `FORTUNA_WORKERS`/`FORTUNA_MIN_INTERVAL` (pri 2 req/s je dopyt plnej ponuky ~3,2 req/s), `r10` (kapacita WS) → `FORTUNA_LIVE_MAX_FIXTURES`, `r1`/`r5`.
3. Tieňový beh scannera s prázdnymi `TELEGRAM_*`; porovnať `python -m surebet.ingestion status` s validačným dashboardom.
4. Doklady vyhodnotenia (pravidlá stávkovky) pre trhy prenesené z produkčného providera; potom zmeniť ich `evidence` z „neoverené“.
5. Pred odoslaním tipov s Fortunou skontrolovať `ingest_status.json` (`python -m surebet.ingestion status`) a `python -m surebet.ingestion explain fortuna <ufo:mtch:…>`.
