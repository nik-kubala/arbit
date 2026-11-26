# DOXXbet – správa o overení integrácie

Dátum: 2026-11-24 · Adaptér: `surebet/bookmakers/doxxbet/` · Kontrakt: `surebet-odds/1`

CDP cesta je overená **len na záznamoch**; živá prevádzka nebola spustená (žiadny bookmaker traffic).
Natívna hybrid vetva (`feat/doxxbet-ingestion`) naživo overila jeden `E_` odber s REST kontrolou PASS,
dva rebríky STOP (nejednoznačný ownership/sync), ale nie je to táto cesta.

## Rozsah a vstupy

DOXXbet `https://www.doxxbet.sk/`, identita `DOXXbet`, rodina `Doxxbet`. Vstupy: natívne záznamy
`feat/doxxbet-ingestion` (17.–18. 11. 2026, 9 gzip JSON, `fixtures/README.md`), kolektor main
`tools/bet365-cdp/doxx.mjs` + `nike.mjs` + `main.mjs` (plán, upload tvar). Nepoužité: natívny
REST+SignalR adaptér, PulseScore, živý browser, sieť.

## Spôsob objavovania

S pomocou používateľa (branch záznamy +  spätná analýza doxx.mjs). Produkčná architektúra je
browser-dependent CDP (automat + brána), výskum natívny – produkčne sa použijú len verejné POST
odpovede z karty. Reálne požiadavky: **0** v tejto práci (všetko offline, fixture, syntetika).

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.doxxbet.tests` | parametrické offline testy | `DOXXbet kontrakt a arbitráž: OK – 15 testov`, návrat 0 (3.11 aj 3.14; 26. 11. 2026) |
| `python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026, celá sada na vetve `feat/remote-server-deployment`) |
| `python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026) |
| `python -m surebet.ingestion evidence doxxbet` | pokrytie záznamov | návrat 0; offers-prematch 1 212 zápasov, 560 trhov so sémantikou, do arbitráže 365 zápasov / 554 trhov / 1 403 kurzov |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py doxxbet --inspector .` | brána + Inspector E2E | návrat 0 |
| `python -m surebet.cdp_gateway.e2e --chance` | automat `doxx.mjs` (Chrome for Testing) → brána → Inspector → scanner, mock na localhost (začiatky záznamu posunuté o celé dni do budúcnosti) | `E2E OK`: 1 212 zápasov v exporte, 5 090 výberov s cenou, Inspector `eligible` 365, scanner 365 udalostí (`no_engine_markets` 546 = futbal/hádzaná bez dôkazu, `sport_unmapped` 233, `no_participants` 68 dlhodobé) |
| izolované demo (`README.md`) | 3.11 | návrat 0, `Zápasov: 4, surebetov: 0` – demo používa demo providera, nie DOXXbet; 0 surebetov spôsobuje už základ `d7e1d38` |

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | CDP cesta je zvolená podľa cieľa; natívna hybrid existuje, ale nie je to táto cesta |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Živý Chrome automat + brána nespustené; len simulácia doxx.mjs (branch) a offline replay |
| Offline implementačná správnosť | OVERENÉ PRE DOXXbet | 15 testov: mapovanie a dôkazy hlavných trhov, rozdelenie 1X2 + dvojtip bez straty výberu (aj bez dvojtipov), basketbalový víťaz vrátane predĺženia a hokejové úseky s negatívnymi prípadmi, orákulum starého parsera (hokej 1X2 riadny čas, víťaz tenis/volejbal), cdp_source merge/reject/plan/stale/orezanie skončených, E2E arbitráž, wire roundtrip |
| Reálny PREMATCH zber | NEOVERENÉ | Žiadne živé uploady v tejto práci; len záznamy (1 346 + detail 99 trhov) |
| Reálny LIVE zber | NEPOUŽITÉ | INFO.live=False, CDP nezbiera LIVE |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | TrimDoxx vs. collect_all, virtuály, Golden League, cap 1,5/s – len priznané v COVERAGE/INTEGRATION |
| Zostávajúce neoverené správanie | NEOVERENÉ | Živá kapacita/čerstvosť, collect_all v produkcii, Inspector živý E2E |

Aktualizácie a lifecycle: CDP cesta nemá WS delta; aktualizácia = ďalší zoznam/detail; test
`test_cdp_stale_capture_does_not_overwrite_newer` dokazuje requeue guard; starý capture neprepíše nový.
Čerstvosť: `max_age=600 s`, `confirmed_at=captured_at`. Fail-closed: trimDoxx detail bez SportID sa
odmieta `parse_error`, LIVE sa z PREMATCH zdroja neexportuje, starší capture neprepíše novší.

## Kompatibilita s inšpektorom kurzov

Vykonaný `check_integration.py doxxbet --inspector <worktree W>` – jeho `check_inspector.py` časť dáva
verdikt kontrakt + Inspector E2E. Ak konto používa NOT PERFORMED (chýba Inspector worktree v tejto
vetve), spustiť:

```sh
python .omp/skills/bookmaker-integration/scripts/check_inspector.py doxxbet --inspector /Users/nkubala/.local/share/opencode/worktree/e44edc/feat/remote-server-deployment
```

a výsledok zapísať sem. Predbežne (offline replay): dáta v Inspectore ukázateľné
(`surebet.ingestion serve` + Inspector `--export`), bez živého Chrome.

## Neoverené predpoklady

Cap 1,5/s a zoznamové cadencie (doxx.mjs) naživo; collect_all=true produkčne posiela raw; timetable
`wanted/hot` sadne do nového plánovacieho formátu brány (`plan[kind][SITE]`); fixture ID platia
aj pre bridge merge s inými producentmi rovnakej identity (nie sú, len DOXXbet/CDP existuje).

## Obmedzenia a zostávajúca práca

Bez živej prevádzky **nie je to pripravené na ostrú prevádzku**: spustiť bránu + automat na serveri,
zmerať čerstvosť/kapacitu, dolinkovať `collect_all=true` v `tools/bet365-cdp`, dobehnúť
`check_integration` na 3.11 aj 3.14 a demo, získať DES `INGEST_REMOTE` token.
