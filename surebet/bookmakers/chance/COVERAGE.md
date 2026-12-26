# Chance – pokrytie

Posledné meranie: 26. 12. 2026 · zdroj čísel: záznamy vo `fixtures/` (reálne odpovede chance.sk z 25. 12. 2026;
`python -m surebet.ingestion evidence chance`). Živý beh adaptéra zatiaľ nebežal (aktivácia gateway je
koordinovaná zmena – INTEGRATION.md „Známe obmedzenia“).

## Zhrnutie

Na reálnych záznamoch chance.sk je overené spracovanie celého zoznamu ponuky (1043 zápasov, 22 športov,
173 súťaží, 1802 trhov, 4204 výberov) a dvoch detailov (446 resp. 408 trhov, 923 resp. 877 výberov),
pričom detaily dávajú do arbitráže 33 trhov / 73 kurzov na zápas. Zo zoznamu sa do arbitráže nedostane nič
(trhy bez eventStatId nemajú význam do detailu) – to je vlastnosť vrstvy, nie chyba. Živý zber, tempo,
pokrytie detailov v čase a obnova po bloku nie sú overené (NEOVERENÉ). „Úplné“ sa tvrdí len pre rozsah
uvedených záznamov.

## Overené športy, súťaže, zápasy a trhy

Tabuľka a detaily z `python -m surebet.ingestion evidence chance` (26. 12. 2026):

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| overview-prematch | 1043 (0) | 22 | 173 | 1802 | 22 | 4204 (4177) | 0 (0) | 0 / 0 / 0 |
| detail-8834443 | 1 (0) | 1 | 1 | 446 | 62 | 923 (898) | 38 (11) | 1 / 33 / 73 |
| detail-8834445 | 1 (0) | 1 | 1 | 408 | 54 | 877 (848) | 38 (11) | 1 / 33 / 73 |

### overview-prematch

- Športy (natívny → scanner): `107` → NEZMAPOVANÝ, `11` → NEZMAPOVANÝ, `128` → NEZMAPOVANÝ, `13` → NEZMAPOVANÝ, `14` → NEZMAPOVANÝ, `16` → soccer, `169` → NEZMAPOVANÝ, `188` → esports, `2` → NEZMAPOVANÝ, `20` → handball, `208` → NEZMAPOVANÝ, `23` → icehockey, `25` → NEZMAPOVANÝ, `31` → NEZMAPOVANÝ, `40` → tabletennis, `41` → NEZMAPOVANÝ, `42` → NEZMAPOVANÝ, `43` → tennis, `47` → volleyball, `5` → NEZMAPOVANÝ, `6` → NEZMAPOVANÝ, `7` → basketball
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 860, `sport_unmapped` 176, `no_participants` 7
- Vyradené trhy: `unclassified` 1530
- Trhy bez sémantiky: 1 typov; najčastejšie (typ, počet, príklad – dôvod): `` 1530× ( – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 1043
- Menej trhov, než stávkovka uvádza: declared `countEventTables` (napr. 93) vs. collected 2 – zoznam nesie len hlavné trhy, plný rozsah dodá detail

### detail-8834443

- Športy (natívny → scanner): `23` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 7, `home_rt_totals` 6, `home_p1_totals` 4, `away_rt_totals` 3, `away_p1_totals` 1, `away_p2_totals` 1, `away_p3_totals` 1, `h2h_regtime` 1, `home_p2_totals` 1, `home_p3_totals` 1, `p1_dc` 1, `p1_h2h` 1, `p2_dc` 1, `p2_h2h` 1, `p3_dc` 1, `p3_h2h` 1, `rt_btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 408, `market_suspended` 5
- Trhy bez sémantiky: 57 typov; najčastejšie (typ, počet, príklad – dôvod): `GOAL_SCORERS-1/0` 132× (Strelec v zápase vrátane predĺženia – typ trhu nie je overený), `TOTAL_PLAYER_POINTS-1/0` 120× (Počet kanadských bodov hráča v zápase vrátane predĺženia – typ trhu nie je overený), `SHOOTER_AND_WINNER-1/1` 22× (Strelec a výsledok zápasu bude – typ trhu nie je overený), `TOTAL_GOALS_2_PLAYERS-1/0` 15× (Hráči dajú dohromady gólov v zápase vrátane predĺženia (2 hráči) – typ trhu nie je overený), `ASIAN_HANDICAP_2W_HOME-1/1` 9× (Handicap v zápase – detail 'ASIAN_HANDICAP_2W_HOME-1/1' pre šport 'icehockey' nie je doložený), `TOTAL_ASSIST_PLAYER-1/0` 9× (Počet asistencií hráča v zápase vrátane predĺženia – typ trhu nie je overený), `ASIAN_TOTAL-1/3` 7× (Počet gólov v 1. tretine – detailový počet gólov/gamov: nepodporovaný šport, prípona (napr. -1/0 do rozhodnutia), celá alebo štvrťová čiara), `MATCH_BET_AND_TOTALS-1/1` 7× (Výsledok zápasu a počet gólov v zápase – detail MATCH_BET_AND_TOTALS-1/1 pre šport 'icehockey' nie je doložený), `TOTAL_PARTICIPANT-1/1` 7× (Počet gólov tímu v zápase – čiara 4.0 nie je polovičná (.5): celá čiara má push a štvrťová delený vklad – binárny význam je doložený len pre .5), `ASIAN_TOTAL-1/1` 6× (Počet gólov v zápase – čiara 3.0 nie je polovičná (.5): celá čiara má push a štvrťová delený vklad – binárny význam je doložený len pre .5), `WINS_AT_LEAST_X_GAMEPARTS-1/1` 6× (Tím vyhrá aspoň jednu tretinu – tím vyhrá aspoň jeden polčas alebo N. polčas vyhrá obidva polčasy; scanner takú rodinu nepozná), `ASIAN_TOTAL-1/0` 4× (Počet gólov do rozhodnutia – detailový počet gólov/gamov: nepodporovaný šport, prípona (napr. -1/0 do rozhodnutia), celá alebo štvrťová čiara)
- Zápasy len s čiastočným zoznamom trhov: 1 (capture má tabuľku s prázdnym layout boxom → complete=False)

### detail-8834445

- Športy (natívny → scanner): `23` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 7, `home_rt_totals` 6, `home_p1_totals` 4, `away_rt_totals` 3, `away_p1_totals` 1, `away_p2_totals` 1, `away_p3_totals` 1, `h2h_regtime` 1, `home_p2_totals` 1, `home_p3_totals` 1, `p1_dc` 1, `p1_h2h` 1, `p2_dc` 1, `p2_h2h` 1, `p3_dc` 1, `p3_h2h` 1, `rt_btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 370, `market_suspended` 5
- Trhy bez sémantiky: 49 typov; najčastejšie rovnaké rodiny ako detail-8834443 (GOAL_SCORERS-1/0 126×, TOTAL_PLAYER_POINTS-1/0 93×, SHOOTER_AND_WINNER-1/1 26×, …) – dôvody viď výpis evidence
- Zápasy len s čiastočným zoznamom trhov: 1

## Dôkazy úplnosti

PREMATCH (záznamy 25. 12. 2026): deklarované vs. zozbierané – zoznam: `pagination.nextPage=false`,
`matchesTotalCount` po superšportoch súhlasí s 1043 unikátnymi ID (capture celá ponuka v 1 stránke);
každý zápas má `countEventTables` (declared_markets), zoznam nesie len 2 trhy/zápas – plný rozsah dodá
detail. Detail: úplnosť sa tvrdí len s dôkazom GROUP_ALL (`complete=True`); capture 8834443 má prázdny
layout box → complete=False (fail closed, trhy sa zbierajú, rozsah sa netvrdí). LIVE: NEPOUŽITÉ
(INFO.live=False). Živý beh N min: NEOVERENÉ (adaptér zatiaľ nebol nasadený).

## Dostupné verzus zbierané

Zber zahŕňa aj neznáme športy (`sport_unmapped`) a trhy (s `note`). SRL sa filtruje v oboch cestách
(`filtered_srl_events`). Bunky musia mať kladné celočíselné ID trhu aj výberu. Záznam prehľadu obsahuje
jednu výplň `id=0, eventId=0` pri zápase 8673877. Nezbiera sa: LIVE (INFO.live=False), v3 pohľady `POST /rest/offer/v3/offer` (nie sú
vo fixtures – cesta ich fail-closed odmieta), trhy za CF challenge (kolektor pri challenge stojí – neobchádza
sa). Režim: schválená browser-dependent výnimka (karta /kurzy v automate) – verdikt nie je dôkaz úplnosti;
Coverage.gaps v `cdp_source.py` menuje všetky filtre a stropy.

## PREMATCH a LIVE

PREMATCH: automaticky objavuje zo zoznamu (capture dokazuje tvar a počty), detaily podľa plánu brány
(wanted/hot); overené záznamom = spracovanie a export do arbitráže (33 trhov/73 kurzov na detail);
reálnym behom = NEOVERENÉ. LIVE: NEPOUŽITÉ – touto cestou sa nezbiera.

## Čerstvosť a obnova

`max_age=300 s` (kandidátsky TTL PREMATCH), `confirmed_at` = kotva started_at/captured_at na úrovni trhov
(started_at len ak <= captured_at a nepredbieha hodiny o > CLOCK_AHEAD_SEC=5 s; inak odmietnutie),
`observed_at` = lokálny čas prijatia; HEALTH_TTL=30 s. Správanie pri duplicite, requeue mimo poradia, staršom zozname a neúplnom detaile dokazujú
testy: `test_duplicate_accept_idempotent`, `test_detail_requeue_older_ignored`,
`test_overview_then_detail_then_overview`, `test_complete_detail_authoritative_for_market_set`.
Namerané intervaly obnovy zo živého behu: NEOVERENÉ. Offline testy obnovy nie sú reálnym overením obnovy.

## Sémantika trhov

Klasifikované (detail, oba capture): 38 trhov / 11 typov – víťaz riadneho času 3-cestný (h2h_regtime),
dvojitá šanca, totals .5 (rt_totals, home/away, p1–p3), periodové víťazy/dvojité šance tretín, btts; dôkaz =
zdieľané overené pravidlá `tipsport/mapping.py` nad bajtovo identickými natívnymi kódmi (VERIFICATION.md).
Neklasifikované: zoznam 1802 trhov, z toho 1530 vyradených mostom ako `unclassified` po filtrovaní zápasov; detail 408
resp. 370 trhov / 57 resp. 49 typov (hráčové trhy GOAL_SCORERS, TOTAL_PLAYER_POINTS, ázijské handicapy pre
hokej, celé/štvrťové čiary s push, …) – každý s note s dôvodom; na overenie by bolo treba dôkaz vyhodnotenia
(predpisy stávkovky alebo settlement evidence), nie len názov.

## Neznáme, medzery a nepodporované

Živý beh (tempo, pokrytie detailov, obnova po CF challenge/bloku) NEOVERENÝ; v3 pohľady nezachytené;
stránkovanie `nextPage=true` nevyskytlo sa v capture; pasívny update stream pre PREMATCH NEOVERENÝ;
vyhodnotenie neklasifikovaných typov trhov NEOVERENÉ (chýba dôkaz). Zapojenie do gateway je v tomto PR
Hotovo (odvodené `KNOWN_SITES`, central-only štart, izolácia od Tipsportu, offline ingest→plan→export
v `cdp_gateway/tests_chance.py`); samotná aktivácia je blokovaná kanonickým vetom `denied_403`
v `source_budgets.json` (default OFF) – odstránenie veta je revidovaná zmena registra mimo tohto PR.

## Ako meranie zopakovať

```sh
cd "$(mktemp -d)" && PYTHONPATH=<repo> uv run --no-project --python 3.11 \
  --with-requirements <repo>/requirements.txt python -m surebet.ingestion evidence chance
python -m surebet.bookmakers.chance.tests   # rovnaké prostredie
```
