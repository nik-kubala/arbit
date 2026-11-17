# Fortuna – správa o overení integrácie

Dátum: 17. 11. 2026 (doplnené po porte produkčných pravidiel a oprave nálezov review) · Adaptér: `surebet/bookmakers/fortuna/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Overuje sa port Fortuny z vetvy `feat/fortuna-complete` @ 9dd4b90 na adaptér nad kontraktom `surebet-odds/1`, rozšírenie o pravidlá produkčného providera `surebet/providers/fortuna.py` a dokumentácia (`INTEGRATION.md`, `COVERAGE.md`). Vstupy: kód adaptéra (`surebet/bookmakers/fortuna/{__init__,mapping,adapter,hub_source,tests,tests_hub}.py`), natívne balíky (`surebet/fortuna/*`), zberná vrstva (`surebet/ingestion/*`), hub/receiver (`surebet/fortuna_feed/*`), konfigurácia (`surebet/config.py`), záznamy vo `surebet/fortuna/fixtures/` (golden detail 1 706 trhov / 2 796 výsledkov, overview dávky, dve WS session) a architektúra (`docs/ingestion-architecture.md`). Žiadny nový zber z reálnej stránky.

## Spôsob objavovania

Autonómne, čítaním kódu, záznamov a dokumentácie a spúšťaním výhradne offline/localhost príkazov. Protokol a limity boli prevzaté z kódu (`ingestion/transport/http.py`, `fortuna/live.py`, `fortuna/prematch.py`) a z lokálnych záznamov, nie z reálnej premávky. Čo sa NEDALO preskúmať: žiadny prístup k reálnej Fortune (pravidlo repozitára zakazuje sieť na stávkovku bez súhlasu), preto správanie skutočnej stránky, jej limity a kapacita zostávajú na ručnom overení.

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `venv/bin/python -m surebet.tests` (spúšťa aj `ingestion.tests`, `bookmakers.*.tests*`, `fortuna.tests*`, `fortuna_feed.tests`) | 3.11 aj 3.14 | `Všetky testy prešli ✅`, rc 0 (oba) |
| `venv/bin/python -m surebet.fortuna_validation.tests` | 3.11 aj 3.14 | `Fortuna validation: všetky offline regresie prešli`, rc 0 (oba) |
| `PYTHONPATH=<repo> <venv s playwright>/bin/python -m surebet.fortuna_feed.e2e --collector-only` (Chromium iba proti localhost mocku) | 3.14 | `Fortuna collector E2E: PASS; … golden1706/2796, LIVE41 zo zberového WS, … PREMATCH/LIVE export; iba localhost`, 141,7 s, rc 0 |
| `PYTHONPATH=<repo> <venv s playwright>/bin/python -m surebet.fortuna_feed.e2e` (celé, iba localhost) | 3.14 | `Fortuna extension Chrome E2E: PASS; 38 športov, automatická navigácia, golden1706/2796, LIVE41 …, PREMATCH export, 429 brzda, … Stop/freshness/403/vlastníctvo/sanitizácia; iba localhost`, 193,4 s, rc 0 |
| `venv/bin/python -m surebet.bookmakers.fortuna.tests` | 3.11 aj 3.14 | `… testy prešli – OK; recorded() pokrýva 15 zachytení`, rc 0 — obsahuje zhodu s dvomi orákulami (referenčná `fortuna/normalize.py`, produkčný `providers/fortuna.py`) na všetkých záznamoch |
| `node surebet/fortuna_feed/chrome_extension/selftest.mjs` | Node | `OK: 47 behavior scénarov`, rc 0 (rozšírenie nezmenené) |
| izolované demo `surebet.main --demo --once` (dočasný adresár, prázdne `TELEGRAM_*`) | 3.11 aj 3.14 | `Zápasov: 4, surebetov: 4, nových správ: 4`, rc 0 |
| jednorazový loopback test: `/odds/v1` server so zaznamenanými LIVE zápasmi (Tipsport + zrkadlo ×1,25 ako FortunaSK), scanner `--live-once` s `BOOKMAKERS=fortuna,tipsport` a `INGEST_REMOTE` na loopback | 3.11 | `LIVE Zápasov: 11, surebetov: 12`, rc 0; `python -m surebet.ingestion status` vypísal oba adaptéry (odhalil a opravil sa chýbajúci zápis druhého adaptéra do `ingest_status.json` pri `--once`) |
| `venv/bin/python -m surebet.ingestion evidence fortuna` | 3.11 | 15 riadkov tabuľky, rc 0 (vložené do `COVERAGE.md`) |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py fortuna` | 3.11 | `OK: surebet/bookmakers/fortuna passes the integration gate …`, `evidence rows: 15, stale: 0`, rc 0 |
| lokálne meranie veľkosti dávok: `tests_hub.Wire` + `tests_hub._golden_hub` + `contract.to_json` | 3.11 | snapshot `1455614` B, prázdna delta `425` B (PREMATCH) / `437`/`431` B (LIVE), rc 0 |

## Pokrytie

- **Objavovanie:** deklarovaný rozsah sa porovnáva so zozbieraným cez `Coverage`/`coverage.measure`; proti reálnej ponuke je bez nezávislého menovateľa NEOVERENÉ (detaily v `COVERAGE.md`).
- **Trhy:** zbierajú sa všetky trhy a výsledky, ktoré parser pozná; `Semantics` má 5 hokejových typov, 10 futbalových typov prenesených z produkčného providera (vyhodnotenie neoverené) a pravidlá podľa presného názvu (`COVERAGE.md`, „Sémantika trhov“). Hokejové handicapy `0w-04`/`0w-0e` zámerne bez sémantiky – produkčné pravidlo na reálnych dátach nikdy nezabralo.
- **Aktualizácie:** PREMATCH detail je autoritatívna plná náhrada, prehľad doplnkový kanál; LIVE WS náhrada celého trhu s oknom a AMBIGUOUS blokovaním (`INTEGRATION.md`, „Úvodný stav a priebežné aktualizácie“).
- **Obnova po výpadku:** `Health.usable=False` pri mŕtvom vlákne, HTTP pauze (401/403/429) a terminálnom WS; strata kontinuity (`epoch`/`after`) vyžaduje novú snímku (testy vymenované v `COVERAGE.md`, „Čerstvosť a obnova“).
- **Falošné arbitráže:** trh bez doloženého významu sa neporovná, dva trhy s rovnakým kľúčom sa vyradia oba (`duplicate_key`); dôkaz je v `bridge.py` a v testoch `bookmakers/fortuna/tests.py`.

## Neoverené predpoklady

- **Správanie reálnej stránky a limity** – žiadna požiadavka nešla na Fortunu. Overenie: probe `python -m surebet.fortuna.probe r1/r5/r9/r10` (spúšťa človek, mimo bežiaceho scannera, pri 403/429 okamžitý koniec) a tieňový beh `r7` so scannerom a prázdnymi `TELEGRAM_*`.
- **Chromium E2E browser zberu** – výsledok lokálneho behu proti mocku je v tabuľke vyššie; reálny Chrome proti Fortune nespúšťal nikto.
- **Natívny REST/WS adaptér po portáži** – čerstvosť, súbežnosť REST a kapacita WS odberov sú z kódu a záznamov, nie z reálneho behu (NEOVERENÉ).
- **Význam neklasifikovaných trhov** (presný výsledok, hráčske trhy, handicap `0w-04`, rozdiel `fixturesCount`/outrighty) stojí na úsudku; overil by ho nový HAR z reálnej stránky a nové pravidlá + testy (probe R4).
- **Plošná úplnosť katalógu** – `complete=True` tvrdí len dokončený prechod tým, čo sa objaviť dalo; nezávislý menovateľ neexistuje.
- **Vzdialený režim nemá `refresh`/`boost`** – platí preň len `INGEST_MAX_SEND_AGE_SEC`.

## Obmedzenia a zostávajúca práca

**Integrácia nie je pripravená na ostrú prevádzku, kým sa neoverí proti reálnej stránke.** Offline suity, demo a loopback beh scannera sú hotové (tabuľka vyššie). Zostáva:

1. Ručné overenie proti Fortune (spúšťa človek, mimo bežiaceho scannera): probe `r9` (súbežnosť REST) → `FORTUNA_WORKERS`/`FORTUNA_MIN_INTERVAL`, `r10` (kapacita WS) → `FORTUNA_LIVE_MAX_FIXTURES`, `r1`/`r5` (objavovanie a LIVE).
2. Tieňový beh scannera s `BOOKMAKERS=fortuna` a prázdnymi `TELEGRAM_*`; porovnať `python -m surebet.ingestion status` s validačným dashboardom.
3. Doklady vyhodnotenia (pravidlá stávkovky) pre trhy prenesené z produkčného providera; potom zmeniť ich `evidence` z „neoverené“.
4. Pred odoslaním tipov s Fortunou skontrolovať `ingest_status.json` (`python -m surebet.ingestion status`) a `python -m surebet.ingestion explain fortuna <ufo:mtch:…>`.
