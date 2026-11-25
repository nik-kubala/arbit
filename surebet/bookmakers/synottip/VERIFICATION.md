# Synottip – správa o overení integrácie

Dátum: 2026-11-24 · Adaptér: `surebet/bookmakers/synottip/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Synottip (sport.synottip.sk) – CDP prematch cesta na vetve `feat/remote-server-deployment`.
Vstupy: natívna vetva `feat/synottip-ingestion` (`mapping.py` celé, fixture
`prematch_ext_3925289` – Bodo Glimt – LASK Linz z HAR 17. 11. 2026, pravidlová časť testov) a
zberač `tools/bet365-cdp/tipos.mjs` (`SITES.synottip`, `TiposCollector`, `tiposLoop`
v `main.mjs` synottip standalone via `sites`). LIVE/Hub vetva sa nepreberá (pozri Prečo táto
stratégia v INTEGRATION.md).

## Spôsob objavovania

S pomocou používateľa (história ветve a HAR záznamy) – žiadny nový výskum voči reálnej stránke.
Žiadny síťový ruch do SynotTipu v tejto práci (offline).

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `venv/bin/python -m surebet.bookmakers.synottip.tests` | 3.11 aj 3.14 | `Synottip adaptér: OK – 10 testov` |
| `venv/bin/python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026) |
| `venv314/bin/python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026) |
| `venv/bin/python -m surebet.ingestion evidence synottip` | 3.11 | 1 záznam, `46 (7)` trhov so sémantikou |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py synottip --inspector .` | 3.11 | návrat 0 |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_inspector.py synottip --inspector .` | 3.11 | OK |
| `venv/bin/python -m surebet.cdp_gateway.e2e --chance` | automat `tipos.mjs` (`SITES.synottip`, Chrome for Testing) → brána → Inspector → scanner, mock na localhost | `E2E OK`: 4 uploady, 80 zápasov, 39 684 výberov s cenou, Inspector `ingesting`, 68 zápasov pre arbitráž, scanner 68 udalostí (12 bez účastníkov) |
| izolované demo (`README.md`) | 3.11 | návrat 0 – demo nepoužíva Synottip; nič neodoslalo |

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NESPLNENÉ | Natívna vetva skončila denied – prevádzka ide CDP cestou, nie natívne (INTEGRATION.md „Prečo táto stratégia“). |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | CDP automat a brána bežali iba proti localhost mocku (`surebet.cdp_gateway.e2e`); reálna stránka nespustená. |
| Offline implementačná správnosť | OVERENÉ | `tests.py` 10 testov (recorded, classify, CDP accept/reject/plan/resync/orezanie skončených, E2E arbitrage a false look-alikes) + gate evidence + mock E2E. |
| Reálny PREMATCH zber | NEOVERENÉ | Žiadne spojenie s reálnou stránkou (pravidlom práce). |
| Reálny LIVE zber | NESPLNENÉ | LIVE sa vedome nezbiera (`info.live=False`) – pre CDP cestu neponúkaný; natívny LIVE hub zostáva na vetve. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Len jeden historický detail (futbal, 194 trhov); rozsah katalógu/stránkovania nie je známy (COVERAGE.md). |
| Zostávajúce neoverené správanie | NEOVERENÉ | Živý automat (403/429/challenge/silent), úplnosť zoznamov. Overenie: etapa 4 runbooku `docs/remote-server-deployment.md` so súhlasom. |

## Kompatibilita s inšpektorom kurzov

`check_inspector.py synottip --inspector W`: OK (kontrakt + inspector E2E) – PREMATCH zdroj
`prematch` s `ensure`-schválanými trhmi (h2h, totals, handicap, 1h), bez LIVE.
`check_integration.py synottip --inspector W` taktiež prechádza (contract + inspector E2E).

## Neoverené predpoklady

- CDP automat skutočne získane tokeny z webu a udržuje tempo bez blokovania stránkou – overiť naživo (so súhlasom).
- Plné GameIds zoznamy štyroch športov postačujú pre spotrebný plán (hot/wanted) – overiť naživo.
- `UnpaginatedEventCount` je spoľahlivá horná hranica – overiť naživo.
- `max_age = 360 s` postačuje pre interval zoznamov (~10 s) – časť, overiť frekvenciou potvrdení.

## Obmedzenia a zostávajúca práca

Integrácia nie je pripravená na ostrú prevádzku: živý zber neoverený. Offline sú zelené modulové testy,
celá sada na 3.11 aj 3.14 a mock E2E automat → brána → Inspector → scanner. Ďalší krok: etapa 4
runbooku so súhlasom, potom prvé meranie `surebetctl status` / Inspector „Prevádzka“.
