# Tipos – pokrytie

Posledné meranie: 17. 11. 2026 · zdroj čísel: záznamy vo fixtures (14:06 a 14:54 SEČ) a živý beh 5 min 59 s
(15:36:54–15:42:53 SEČ, `python -m surebet.ingestion serve`, `BOOKMAKERS=tipos`, predvolené
`TIPOS_CYCLE_SEC=180`, `TIPOS_MIN_INTERVAL=1.0`, `TIPOS_LIVE_SEC=3`, izolovaný adresár bez `.env`);
časovanie PRE-MATCH prechodov z prvého behu (14:18:23–14:22:50)

## Zhrnutie

- PRE-MATCH je úplný voči tomu, čo stávkovka sama deklaruje: živý beh zozbieral 31/31 športov,
  1 839/1 839 zápasov (`UnpaginatedEventCount`) a 134 964 zo 134 968 trhov (`DetailCount`); zvyšné 4 trhy
  chýbajú aj v detaile zápasu (nezhoda servera, nie adaptéra).
- LIVE zbiera všetky LIVE zápasy zo zoznamu a ich celú ponuku cez SignalR `livehub`: 66 zo 67 zápasov
  s detailom, 1 819/1 819 trhov, ktoré web uvádza. Zápas, ktorého odber server odmietne (tu 1), má len
  hlavné trhy zo zoznamu – hlásené v `Coverage.gaps` a `pending.fixtures`.
- Klasifikované sú všetky kombinácie, ktoré scanner vie porovnávať a Tipos ich ponúka (154 pravidiel
  v 7 športoch; 24. 11. 2026 pribudli intervalové trhy – víťazný rozdiel, presný počet/rozpätie
  gólov, tímový presný počet – a stávka bez remízy/dvojtip v hokeji, hádzanej, basketbale a
  polčasoch/tretinách/štvrtinách; 26. 11. 2026 pribudli tímové počty gólov/bodov v tretine a štvrtine,
  gemy hráča a počet setov v tenise, „1. polčas / zápas“, rozdiel 1. štvrtiny a kombinácia výsledku
  s počtom bodov v úseku basketbalu); v záznamoch z 17. 11. 2026
  tak pribudlo 251 trhov so sémantikou (6 384 → 6 635) a 820 kurzov do arbitrážneho exportu
  (17 064 → 17 884 kurzov), zvyšok sa zbiera s `note`.
- Overené na záznamoch (offline testy) a troch živých behoch (4,5 až 6 min); dlhodobá prevádzka, limity
  servera (LIVE každé 3 s, SignalR ~250 MB/h) a skutočné upozornenia scannera NEOVERENÉ.

## Overené športy, súťaže, zápasy a trhy

Tabuľka a detaily: výstup `python -m surebet.ingestion evidence tipos` (záznamy vo `fixtures/`, Top 20
zápasov na šport + detail zápasu 2968621 + tri po sebe idúce LIVE odpovede + SignalR prúd piatich LIVE
detailov `hub_stream.json.gz`). Záznam je výber – úplnosť dokazuje živý beh v ďalšej sekcii.

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| events_28.json.gz | 20 (0) | 1 | 2 | 4941 | 182 | 33208 (33208) | 2264 (45) | 19 / 2264 / 8021 |
| events_31.json.gz | 20 (0) | 1 | 4 | 1286 | 42 | 3775 (3775) | 1032 (30) | 18 / 1032 / 2464 |
| events_2.json.gz | 20 (0) | 1 | 11 | 491 | 24 | 1657 (1657) | 336 (9) | 12 / 336 / 672 |
| events_5.json.gz | 20 (0) | 1 | 2 | 2527 | 57 | 7941 (7941) | 1456 (31) | 19 / 1456 / 3228 |
| events_41.json.gz | 20 (0) | 1 | 9 | 462 | 24 | 1044 (1044) | 262 (10) | 19 / 262 / 524 |
| events_43.json.gz | 20 (0) | 1 | 2 | 283 | 7 | 566 (566) | 263 (6) | 20 / 263 / 526 |
| events_54.json.gz | 20 (0) | 1 | 4 | 487 | 23 | 1377 (1377) | 420 (18) | 17 / 420 / 1170 |
| events_42.json.gz | 15 (0) | 1 | 3 | 253 | 21 | 805 (805) | 0 (0) | 0 / 0 / 0 |
| event_2968621.json.gz | 1 (0) | 1 | 1 | 109 | 40 | 279 (279) | 86 (30) | 1 / 86 / 194 |
| live_1.json.gz | 64 (64) | 11 | 31 | 166 | 31 | 370 (361) | 147 (20) | 49 / 142 / 309 |
| live_2.json.gz | 63 (63) | 10 | 30 | 169 | 31 | 378 (369) | 147 (20) | 49 / 142 / 309 |
| live_3.json.gz | 63 (63) | 10 | 30 | 169 | 31 | 378 (369) | 147 (20) | 49 / 142 / 309 |
| hub_stream.json.gz | 5 (5) | 5 | 5 | 261 | 174 | 686 (657) | 99 (48) | 5 / 99 / 220 |

### events_28.json.gz

- Športy (natívny → scanner): `28` → soccer
- Kľúče trhov v arbitráži: `totals` 264, `ah` 201, `2h_totals` 147, `1h_totals` 140, `eh` 104, `1h_ah` 84, `2h_ah` 83, `x:1h_h2h&h2h&totals` 76, `x:h2h&totals` 76, `2h_eh` 74, `away_totals` 70, `1h_eh` 66, `home_totals` 62, `x:1h_h2h&h2h&1h_totals` 57, `away_2h_totals` 48, `home_2h_totals` 44, `away_1h_totals` 41, `home_1h_totals` 38, `1h_btts` 19, `1h_dc` 19, `1h_dnb` 19, `1h_h2h` 19, `1h_range` 19, `2h_btts` 19, `2h_dc` 19, `2h_dnb` 19, `2h_h2h` 19, `2h_range` 19, `away_range` 19, `btts` 19, `dc` 19, `dnb` 19, `h2h` 19, `home_range` 19, `margin` 19, `range` 19, `x:1h_btts&2h_btts` 19, `x:1h_h2h&1h_btts` 19, `x:1h_h2h&1h_totals` 19, `x:1h_h2h&h2h` 19, `x:2h_h2h&2h_btts` 19, `x:2h_h2h&2h_totals` 19, `x:h2h&btts` 19, `x:totals_2.5&btts` 19
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: `unclassified` 2674
- Trhy bez sémantiky: 147 typov; najčastejšie (typ, počet, príklad – dôvod): `3146` 77× (ŠH - hráč dostane kartu (vrátane predĺženia) – typ trhu nie je overený), `2329` 76× (ŠH - góly hráča (vrátane predĺženia) – typ trhu nie je overený), `54` 76× (Dvojtip a počet gólov – kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva), `2328` 74× (ŠH - asistencie hráča (vrátane predĺženia) – typ trhu nie je overený), `2330` 74× (ŠH - strely hráča (vrátane predĺženia) – typ trhu nie je overený), `2331` 74× (ŠH - strely hráča na bránu (vrátane predĺženia) – typ trhu nie je overený), `2332` 74× (ŠH - odobratie lopty hráčom (tackles) (vrátane predĺženia)  – typ trhu nie je overený), `22` 46× (Handicap 0:4 – európsky handicap: chýba výsledok), `212` 40× (Počet rohov – typ trhu nie je overený), `2823` 40× (Počet bodov za udelené karty – typ trhu nie je overený), `445` 40× (Celkový počet udelených kariet (ŽK=1, ŽK/ČK=2, ČK=2) – typ trhu nie je overený), `27` 32× (Bosna a Hercegovina celkový počet gólov – chýba strana alebo rôzne čiary)

### events_31.json.gz

- Športy (natívny → scanner): `31` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 111, `rt_eh` 94, `home_rt_totals` 91, `away_rt_totals` 90, `totals` 61, `rt_ah` 58, `ah` 40, `dc` 18, `dnb` 18, `h2h_regtime` 18, `p1_ah` 18, `p1_btts` 18, `p1_dc` 18, `p1_dnb` 18, `p1_h2h` 18, `p1_totals` 18, `p2_ah` 18, `p2_btts` 18, `p2_dc` 18, `p2_dnb` 18, `p2_h2h` 18, `p2_totals` 18, `p3_ah` 18, `p3_btts` 18, `p3_dc` 18, `p3_dnb` 18, `p3_h2h` 18, `p3_totals` 18, `rt_btts` 18, `rt_margin` 18, `x:h2h_regtime&rt_totals` 18, `h2h` 10, `home_p1_totals` 8, `home_p2_totals` 8, `home_p3_totals` 8, `away_p1_totals` 7, `away_p2_totals` 7, `away_p3_totals` 7
- Vyradené zápasy: `no_participants` 2
- Vyradené trhy: `unclassified` 251
- Trhy bez sémantiky: 18 typov; najčastejšie (typ, počet, príklad – dôvod): `116` 54× (1. tretina - Nepár/Pár (počet gólov) – typ trhu nie je overený), `106` 42× (1. tretina - 1. gól – typ trhu nie je overený), `111` 42× (1. tretina - Posledný dá gól – typ trhu nie je overený), `104` 18× (Tretina s najviac gólmi – typ trhu nie je overený), `33` 18× (Nepár/Pár (počet gólov) – nepár/pár počet gólov/bodov – scanner párnosť neporovnáva), `5` 18× (Presný výsledok – typ trhu nie je overený), `79` 14× (1. gól – typ trhu nie je overený), `88` 14× (Posledný gól – typ trhu nie je overený), `103` 10× (Nepár/Pár (vrátane predĺženia a nájazdov) – typ trhu nie je overený), `99` 10× (Bude predĺženie – typ trhu nie je overený), `102` 2× (Počet gólov (vrátane predĺženia a nájazdov) – chýba strana alebo rôzne čiary), `22` 2× (Handicap 3:0 – európsky handicap: chýba výsledok)

### events_2.json.gz

- Športy (natívny → scanner): `2` → tennis
- Kľúče trhov v arbitráži: `games_totals` 84, `games_ah` 66, `set1_games_totals` 45, `set1_games_ah` 29, `away_games_totals` 27, `home_games_totals` 26, `sets_ah` 23, `h2h` 12, `set1_h2h` 12, `set2_h2h` 12
- Vyradené zápasy: `no_participants` 8
- Vyradené trhy: `unclassified` 147
- Trhy bez sémantiky: 17 typov; najčastejšie (typ, počet, príklad – dôvod): `10` 12× (Zverev, Alexander vyhrá set – typ trhu nie je overený), `11` 12× (Shelton, Ben vyhrá set – typ trhu nie je overený), `12` 12× (1. set a zápas – typ trhu nie je overený), `173` 12× (Presný počet setov – presný počet setov – interval v setoch scanner neporovnáva (2-rozmerný výsledok)), `177` 12× (Zverev, Alexander vyhrá presne 1 set – typ trhu nie je overený), `178` 12× (Shelton, Ben vyhrá presne 1 set – typ trhu nie je overený), `3152` 12× (Konečný výsledok zápasu bude 0:2 – typ trhu nie je overený), `5` 12× (Presný výsledok – typ trhu nie je overený), `174` 9× (Gemy - Nepár/Pár – typ trhu nie je overený), `176` 9× (1. set - Presný výsledok – typ trhu nie je overený), `276` 9× (Víťaz a počet gemov v zápase – typ trhu nie je overený), `172` 8× (Kanár v zápase – typ trhu nie je overený)

### events_5.json.gz

- Športy (natívny → scanner): `5` → basketball
- Kľúče trhov v arbitráži: `pts_totals` 245, `pts_ah` 237, `1h_pts_totals` 113, `1h_pts_ah` 73, `away_1h_pts_totals` 55, `home_1h_pts_totals` 55, `2h_pts_ah` 53, `2h_pts_totals` 53, `away_pts_totals` 50, `home_pts_totals` 50, `q2_pts_totals` 50, `q3_pts_totals` 50, `away_q1_pts_totals` 33, `home_q1_pts_totals` 33, `q1_pts_ah` 33, `h2h` 19, `h2h_regtime` 19, `1h_h2h` 11, `2h_dnb` 11, `2h_h2h` 11, `q1_dnb` 11, `q1_h2h` 11, `q1_pts_margin` 11, `q1_pts_totals` 11, `q2_dnb` 11, `q2_h2h` 11, `q3_dnb` 11, `q3_h2h` 11, `q4_dnb` 11, `q4_h2h` 11, `rt_pts_eh` 11, `rt_pts_totals` 11, `1h_dnb` 10, `pts_margin` 10, `x:1h_h2h&1h_pts_totals` 10, `x:h2h_regtime&rt_pts_totals` 10, `x:q1_h2h&q1_pts_totals` 10
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: `unclassified` 1063
- Trhy bez sémantiky: 25 typov; najčastejšie (typ, počet, príklad – dôvod): `3168` 146× (ŠH - Bacon, Dwayne počet bodov (vrátane predĺženia) – typ trhu nie je overený), `3170` 146× (ŠH - body hráča (vrátane predĺženia)  – typ trhu nie je overený), `3173` 108× (ŠH - doskoky hráča (vrátane predĺženia) – typ trhu nie je overený), `3179` 108× (ŠH - Bacon, Dwayne počet doskokov (vrátane predĺženia) – typ trhu nie je overený), `3177` 103× (ŠH - úspešné 3-bodové pokusy hráča (vrátane predĺženia) – typ trhu nie je overený), `3180` 103× (ŠH - Bacon, Dwayne počet úspešných 3-bodových pokusov (vrátane predĺženia) – typ trhu nie je overený), `2328` 85× (ŠH - asistencie hráča (vrátane predĺženia) – typ trhu nie je overený), `3178` 85× (ŠH - Bacon, Dwayne počet asistencií (vrátane predĺženia) – typ trhu nie je overený), `193` 21× (1. štvrtina - Nepár/Pár (počet bodov) – typ trhu nie je overený), `46` 11× (1. polčas / zápas – typ trhu nie je overený), `659` 11× (Štvrtina s najvyšším počtom bodov – typ trhu nie je overený), `73` 11× (1. polčas - Nepár/Pár (počet bodov) – typ trhu nie je overený)

### events_41.json.gz

- Športy (natívny → scanner): `41` → volleyball
- Kľúče trhov v arbitráži: `set1_pts_ah` 57, `set1_pts_totals` 48, `sets_ah` 20, `h2h` 19, `set1_h2h` 19, `set2_h2h` 19, `set3_h2h` 19, `pts_totals` 17, `pts_ah` 16, `sets_totals` 12, `away_pts_totals` 8, `home_pts_totals` 8
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: `unclassified` 199
- Trhy bez sémantiky: 13 typov; najčastejšie (typ, počet, príklad – dôvod): `173` 19× (Presný počet setov – presný počet setov – interval v setoch scanner neporovnáva (2-rozmerný výsledok)), `267` 19× (1. set - Nepár/Pár (počet bodov) – typ trhu nie je overený), `270` 19× (BK Tromso vyhrá presne 2 sety – typ trhu nie je overený), `271` 19× (VC Lorentzweiler vyhrá presne 2 sety – typ trhu nie je overený), `5` 19× (Presný výsledok – typ trhu nie je overený), `10` 16× (BK Tromso vyhrá set – typ trhu nie je overený), `11` 16× (VC Lorentzweiler vyhrá set – typ trhu nie je overený), `268` 16× (Bude sa hrať 4. set – typ trhu nie je overený), `269` 16× (Bude sa hrať 5. set – typ trhu nie je overený), `12` 10× (1. set a zápas – typ trhu nie je overený), `177` 10× (BK Tromso vyhrá presne 1 set – typ trhu nie je overený), `178` 10× (VC Lorentzweiler vyhrá presne 1 set – typ trhu nie je overený)

### events_43.json.gz

- Športy (natívny → scanner): `43` → tabletennis
- Kľúče trhov v arbitráži: `set1_pts_ah` 60, `set1_pts_totals` 60, `pts_totals` 52, `pts_ah` 51, `h2h` 20, `set1_h2h` 20
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 20
- Trhy bez sémantiky: 1 typov; najčastejšie (typ, počet, príklad – dôvod): `278` 20× (1. set - Nepár/Pár (počet bodov) – typ trhu nie je overený)

### events_54.json.gz

- Športy (natívny → scanner): `54` → handball
- Kľúče trhov v arbitráži: `rt_totals` 47, `1h_ah` 45, `away_rt_totals` 45, `home_rt_totals` 45, `rt_ah` 45, `h2h_regtime` 17, `1h_dc` 15, `1h_dnb` 15, `1h_h2h` 15, `1h_totals` 15, `2h_dc` 15, `2h_dnb` 15, `2h_h2h` 15, `rt_margin` 15, `x:1h_h2h&h2h_regtime` 15, `x:h2h_regtime&rt_totals` 15, `dc` 13, `dnb` 13
- Vyradené zápasy: `no_participants` 3
- Vyradené trhy: `unclassified` 64
- Trhy bez sémantiky: 6 typov; najčastejšie (typ, počet, príklad – dôvod): `33` 15× (Nepár/Pár (počet gólov) – nepár/pár počet gólov/bodov – scanner párnosť neporovnáva), `50` 15× (Polčas s viac gólmi – typ trhu nie je overený), `73` 15× (1. polčas - Nepár/Pár (počet gólov) – typ trhu nie je overený), `93` 15× (2. polčas - Nepár/Pár (počet gólov) – typ trhu nie je overený), `20` 2× (Dvojtip – neočakávaná sada výsledkov), `21` 2× (Stávka bez remízy – neočakávaná sada výsledkov)

### events_42.json.gz

- Športy (natívny → scanner): `42` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 15
- Vyradené trhy: –

### event_2968621.json.gz

- Športy (natívny → scanner): `31` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 10, `totals` 9, `rt_ah` 7, `home_rt_totals` 6, `away_rt_totals` 5, `rt_eh` 5, `ah` 4, `home_p1_totals` 3, `home_p2_totals` 3, `home_p3_totals` 3, `away_p1_totals` 2, `away_p2_totals` 2, `away_p3_totals` 2, `dc` 1, `dnb` 1, `h2h` 1, `h2h_regtime` 1, `p1_ah` 1, `p1_btts` 1, `p1_dc` 1, `p1_dnb` 1, `p1_h2h` 1, `p1_totals` 1, `p2_ah` 1, `p2_btts` 1, `p2_dc` 1, `p2_dnb` 1, `p2_h2h` 1, `p2_totals` 1, `p3_ah` 1, `p3_btts` 1, `p3_dc` 1, `p3_dnb` 1, `p3_h2h` 1, `p3_totals` 1, `rt_btts` 1, `rt_margin` 1, `x:h2h_regtime&rt_totals` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 23
- Trhy bez sémantiky: 17 typov; najčastejšie (typ, počet, príklad – dôvod): `106` 3× (1. tretina - 1. gól – typ trhu nie je overený), `111` 3× (1. tretina - Posledný dá gól – typ trhu nie je overený), `116` 3× (1. tretina - Nepár/Pár (počet gólov) – typ trhu nie je overený), `103` 1× (Nepár/Pár (vrátane predĺženia a nájazdov) – typ trhu nie je overený), `104` 1× (Tretina s najviac gólmi – typ trhu nie je overený), `22` 1× (Handicap 3:0 – európsky handicap: chýba výsledok), `25` 1× (Celkový počet gólov – chýba strana alebo rôzne čiary), `27` 1× (Slovan Bratislava celkový počet gólov – chýba strana alebo rôzne čiary), `28` 1× (Banská Bystrica celkový počet gólov – chýba strana alebo rôzne čiary), `33` 1× (Nepár/Pár (počet gólov) – nepár/pár počet gólov/bodov – scanner párnosť neporovnáva), `431` 1× (1. tretina - Banská Bystrica počet gólov – chýba strana alebo rôzne čiary), `439` 1× (2. tretina - Banská Bystrica počet gólov – chýba strana alebo rôzne čiary)

### live_1.json.gz

- Športy (natívny → scanner): `164` → NEZMAPOVANÝ, `2` → tennis, `28` → soccer, `31` → icehockey, `32` → NEZMAPOVANÝ, `41` → volleyball, `42` → NEZMAPOVANÝ, `43` → tabletennis, `5` → basketball, `53` → NEZMAPOVANÝ, `66` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `h2h` 40, `ah` 26, `totals` 26, `pts_ah` 8, `games_totals` 6, `h2h_regtime` 6, `rt_pts_ah` 6, `set1_h2h` 6, `set2_h2h` 5, `rt_pts_totals` 4, `rt_ah` 2, `rt_totals` 2, `set4_h2h` 2, `dc` 1, `set5_h2h` 1, `set5_pts_ah` 1
- Vyradené zápasy: `sport_unmapped` 7, `fixture_suspended` 4, `srl_excluded` 3, `no_engine_markets` 1
- Vyradené trhy: `unclassified` 5
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `33` 2× (Nepár/Pár (počet bodov) – nepár/pár počet gólov/bodov – scanner párnosť neporovnáva), `496` 2× (140. bod (vrátane predĺženia) – bodový medzník („N. bod“) – scanner ho neporovnáva), `421` 1× (5. set - Prvý dosiahne 10 bodov – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 64
- Menej trhov, než stávkovka uvádza: [{'fixture': '3019423', 'declared': 119, 'collected': 3}, {'fixture': '3019421', 'declared': 119, 'collected': 3}, {'fixture': '3007974', 'declared': 119, 'collected': 3}, {'fixture': '3017299', 'declared': 114, 'collected': 3}, {'fixture': '3025115', 'declared': 67, 'collected': 3}, {'fixture': '3031815', 'declared': 53, 'collected': 3}, {'fixture': '3031810', 'declared': 53, 'collected': 3}, {'fixture': '3028854', 'declared': 53, 'collected': 3}, {'fixture': '3007979', 'declared': 53, 'collected': 3}, {'fixture': '3007976', 'declared': 53, 'collected': 3}]

### live_2.json.gz

- Športy (natívny → scanner): `164` → NEZMAPOVANÝ, `2` → tennis, `28` → soccer, `31` → icehockey, `32` → NEZMAPOVANÝ, `41` → volleyball, `43` → tabletennis, `5` → basketball, `53` → NEZMAPOVANÝ, `66` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `h2h` 40, `ah` 26, `totals` 26, `pts_ah` 8, `games_totals` 6, `h2h_regtime` 6, `rt_pts_ah` 6, `set1_h2h` 6, `set2_h2h` 5, `rt_pts_totals` 4, `rt_ah` 2, `rt_totals` 2, `set4_h2h` 2, `dc` 1, `set5_h2h` 1, `set5_pts_ah` 1
- Vyradené zápasy: `sport_unmapped` 7, `fixture_suspended` 3, `srl_excluded` 3, `no_engine_markets` 1
- Vyradené trhy: `unclassified` 5
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `33` 2× (Nepár/Pár (počet bodov) – nepár/pár počet gólov/bodov – scanner párnosť neporovnáva), `496` 2× (140. bod (vrátane predĺženia) – bodový medzník („N. bod“) – scanner ho neporovnáva), `421` 1× (5. set - Prvý dosiahne 10 bodov – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 63
- Menej trhov, než stávkovka uvádza: [{'fixture': '3019423', 'declared': 119, 'collected': 3}, {'fixture': '3019421', 'declared': 119, 'collected': 3}, {'fixture': '3007974', 'declared': 119, 'collected': 3}, {'fixture': '3017299', 'declared': 114, 'collected': 3}, {'fixture': '3025115', 'declared': 67, 'collected': 3}, {'fixture': '3031815', 'declared': 53, 'collected': 3}, {'fixture': '3031810', 'declared': 53, 'collected': 3}, {'fixture': '3028854', 'declared': 53, 'collected': 3}, {'fixture': '3007979', 'declared': 53, 'collected': 3}, {'fixture': '3007976', 'declared': 53, 'collected': 3}]

### live_3.json.gz

- Športy (natívny → scanner): `164` → NEZMAPOVANÝ, `2` → tennis, `28` → soccer, `31` → icehockey, `32` → NEZMAPOVANÝ, `41` → volleyball, `43` → tabletennis, `5` → basketball, `53` → NEZMAPOVANÝ, `66` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `h2h` 40, `ah` 26, `totals` 26, `pts_ah` 8, `games_totals` 6, `h2h_regtime` 6, `rt_pts_ah` 6, `set1_h2h` 6, `set2_h2h` 5, `rt_pts_totals` 4, `rt_ah` 2, `rt_totals` 2, `set4_h2h` 2, `dc` 1, `set5_h2h` 1, `set5_pts_ah` 1
- Vyradené zápasy: `sport_unmapped` 7, `fixture_suspended` 3, `srl_excluded` 3, `no_engine_markets` 1
- Vyradené trhy: `unclassified` 5
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `33` 2× (Nepár/Pár (počet bodov) – nepár/pár počet gólov/bodov – scanner párnosť neporovnáva), `496` 2× (140. bod (vrátane predĺženia) – bodový medzník („N. bod“) – scanner ho neporovnáva), `421` 1× (5. set - Prvý dosiahne 10 bodov – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 63
- Menej trhov, než stávkovka uvádza: [{'fixture': '3019423', 'declared': 119, 'collected': 3}, {'fixture': '3019421', 'declared': 119, 'collected': 3}, {'fixture': '3007974', 'declared': 119, 'collected': 3}, {'fixture': '3017299', 'declared': 114, 'collected': 3}, {'fixture': '3025115', 'declared': 67, 'collected': 3}, {'fixture': '3031815', 'declared': 53, 'collected': 3}, {'fixture': '3031810', 'declared': 53, 'collected': 3}, {'fixture': '3028854', 'declared': 53, 'collected': 3}, {'fixture': '3007979', 'declared': 53, 'collected': 3}, {'fixture': '3007976', 'declared': 53, 'collected': 3}]

### hub_stream.json.gz

- Športy (natívny → scanner): `2` → tennis, `28` → soccer, `31` → icehockey, `41` → volleyball, `5` → basketball
- Kľúče trhov v arbitráži: `games_ah` 9, `games_totals` 9, `totals` 6, `h2h` 5, `rt_pts_ah` 5, `home_totals` 4, `q3_pts_totals` 4, `ah` 3, `away_games_totals` 3, `away_totals` 3, `home_games_totals` 3, `q3_pts_ah` 3, `rt_ah` 3, `rt_pts_totals` 3, `rt_totals` 3, `dc` 2, `dnb` 2, `h2h_regtime` 2, `set1_games_ah` 2, `set1_games_totals` 2, `set1_h2h` 2, `sets_ah` 2, `away_q3_pts_totals` 1, `away_range` 1, `btts` 1, `home_q3_pts_totals` 1, `home_range` 1, `p1_ah` 1, `p1_h2h` 1, `p1_totals` 1, `pts_ah` 1, `pts_totals` 1, `q3_dnb` 1, `q3_h2h` 1, `range` 1, `rt_btts` 1, `rt_margin` 1, `set2_h2h` 1, `sets_totals` 1, `x:h2h&btts` 1, `x:h2h&totals` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 162
- Trhy bez sémantiky: 120 typov; najčastejšie (typ, počet, príklad – dôvod): `54` 4× (Dvojtip a počet gólov – kombinovaný trh s dvojtipom – scanner dvojtip v súčine výsledkov neporovnáva), `211` 3× (Rohy - Handicap – typ trhu nie je overený), `212` 3× (Počet rohov – typ trhu nie je overený), `27` 3× (Ukrajina celkový počet bodov – góly/body jedného tímu mimo futbalu/hokeja/hádzanej/volejbalu: scanner nimi porovnáva len tímy týchto športov), `28` 3× (Francúzsko celkový počet bodov – góly/body jedného tímu mimo futbalu/hokeja/hádzanej/volejbalu: scanner nimi porovnáva len tímy týchto športov), `3238` 3× (1. set -  Fils, Arthur počet es – typ trhu nie je overený), `3239` 3× (1. set - Jodar, Rafael počet es – typ trhu nie je overený), `3246` 3× (Fils, Arthur počet es – typ trhu nie je overený), `3247` 3× (Jodar, Rafael počet es – typ trhu nie je overený), `3266` 3× (1.set - celkový počet es – typ trhu nie je overený), `3267` 3× (Počet es v zápase – typ trhu nie je overený), `33` 3× (Nepár/Pár (počet gólov) – nepár/pár počet gólov/bodov – scanner párnosť neporovnáva)


Živý beh (17. 11. 2026, 15:36:54–15:42:53, čísla z `ingest_status.json` a `RemoteAdapter` + `testkit.prices`
na konci behu):

| Zdroj | Športy | Súťaže | Zápasy (deklarované) | Trhy (deklarované) | Výbery (v ponuke) | Trhy so sémantikou | Do arbitráže: zápasy / kľúče / kurzy |
|---|---|---|---|---|---|---|---|
| PRE-MATCH (po 2 úplných prechodoch) | 31 (31) | 374 | 1 839 (1 839) | 134 964 (134 968) | 579 413 (579 413) | 21 760 | 1 261 / 15 006 / 31 949 |
| LIVE (122 odpovedí zoznamu + SignalR) | 10 (10) | 33 | 67 (67), 66 s detailom | 1 819 (1 819) | 6 123 (5 169) | 410 | 51 / 368 / 735 |

Pre porovnanie prvý beh (14:18, LIVE iba zo zoznamu): LIVE 158 z 1 639 trhov, do arbitráže 47 / 99 / 221.

Kľúče v arbitráži (živý beh, PRE-MATCH): `totals` 3 080, `ah` 2 089, `home_totals` 1 686, `away_totals` 1 551,
`1h_totals` 1 279, `h2h` 1 167, `rt_totals` 938, `dc` 602, `rt_ah` 537, `h2h_regtime` 447, `dnb` 445,
`btts` 440, `1h_h2h` 435, `set1_h2h` 236, `pts_totals` 37, `sets_ah` 23, `sets_totals` 14.
LIVE: `totals` 52, `h2h` 47, `rt_totals` 46, `rt_ah` 40, `home_totals` 34, `ah` 30, `dc` 29, `away_totals` 28,
`dnb` 15, `btts` 14, `h2h_regtime` 14, `set1_h2h` 10, `1h_totals` 6, `1h_h2h` 2, `pts_totals` 1.
Zvyšných 578 PRE-MATCH zápasov nejde do arbitráže: nezmapované športy (`sport_unmapped`), dlhodobé
stávky bez súperov (`no_participants`) alebo zápasy bez porovnateľného trhu.

SignalR v behu: 1 spojenie, 1 598 rámcov, 23,5 mil. znakov (~65 KB/s), 1 470 pushov, 14 obnovených odberov
tichých zápasov, 18 odmietnutých pokusov (opakované po 30 s), 0 stratených správ (`lagging`), 0 timeoutov,
0 chýb. HTTP: PRE-MATCH 123 požiadaviek / 101 MB, LIVE 125 (zoznam 122, negotiate + start 2) / 14,6 MB,
všetky úspešné.

## Dôkazy úplnosti

| Krok | Dôkaz |
|---|---|
| Športy | katalóg `GetWebStandardCategories` – 31 športov s ponukou stiahnutých, `pending.sports = 0`; vynechaných 6 `IsVirtual` skratiek sú duplikáty skutočných športov (rovnaké zápasy pod iným ID) |
| Zápasy | stránkovanie po 100 až po `UnpaginatedEventCount`; súčet 1 839 = 1 839 zozbieraných (prvý beh 1 801 = 1 801) |
| Trhy zápasu | `GetWebStandardEvents` so `GameIds` = zjednotenie všetkých typov (342 v behu) vráti pri zápase 2968621 tých istých 109 trhov ako detail `GetWebStandardEventExt` a ako `DetailCount`; v behu 134 964 / 134 968 `DetailCount` |
| Typy trhov | bez `GameIds` server posiela len hlavný trh; s typmi len vlastného športu chýbal „Zápas“ amerického futbalu → zjednotenie naprieč športmi; nový typ v `AvailableGames` spustí nové stiahnutie športu (test `test_paging_and_new_market_types`) |
| Zrušené zápasy | odstránia sa len po úplnom prechode športu (test `test_snapshot_delta_removal_resync`, neúplný šport nič neodstráni) |
| LIVE zápasy | jeden zoznam `GetLiveEventsWL` so všetkými LIVE zápasmi všetkých športov; žiadne stránkovanie |
| LIVE trhy | odpoveď na `subscribeToEventDetail` je celý zápas; v zázname 5/5 zápasov `DetailsCount` = počet trhov v detaile (261), v behu 1 819 / 1 819; zápas, ktorého odber server odmietne (`R: null`), má len zoznamové trhy, `complete=False` a počíta sa v `pending.fixtures` – okrem zápasu bez trhu aj v zozname (web „Udalosť už nie je aktívna“), ten je úplný s 0 trhmi (`no_offer`) |
| Nezávislé porovnanie | počty zápasov v HAR (hokej 173 = `UnpaginatedEventCount` 173, 12. 11. 2026) sedia s tým, čo zobrazuje web; vizuálne porovnanie počtov na webe so živým behom NEOVERENÉ |

## Dostupné verzus zbierané

| Ponuka Tipos | Zbiera sa? | Prečo |
|---|---|---|
| všetky PRE-MATCH športy, súťaže, zápasy | áno | katalóg + stránkovanie |
| všetky PRE-MATCH typy trhov (342 v behu), vrátane hráčskych štatistík | áno | `GameIds` = zjednotenie |
| propagačné skratky katalógu (`IsVirtual=1`, 6×) | nie | duplikáty skutočných športov |
| dlhodobé stávky (víťaz súťaže) | áno, bez `home/away` | bridge ich vyradí (`no_participants`) |
| LIVE zápasy, hlavné trhy (objavovanie, záloha) | áno | `GetLiveEventsWL` |
| LIVE všetky trhy zápasu | áno | SignalR `livehub` `subscribeToEventDetail`; zápas s odmietnutým odberom len hlavné trhy |
| vlastné kombinácie (`CanCustomBet`), Tip dňa, super kurzy | nie | nie sú to trhy jedného zápasu |
| šípky, baseball, e-futbal (164) a ďalšie športy bez pravidiel | áno, `sport=None` | scanner ich neporovnáva |
| `TIPOS_LIVE_SEC=0` | LIVE sa nezbiera | uvedené v `Coverage.gaps` |

## PREMATCH a LIVE

- **PRE-MATCH:** zbiera sa; `GetWebStandardEvents` po športoch. Záznamom overené mapovanie 8 športov
  (Top 20 zápasov), prvým živým behom dva úplné prechody celej ponuky (74 s s objavovaním typov, 43 s bez neho;
  ~40 MB a 72 resp. 41 stránok na prechod, všetky HTTP 200).
- **LIVE:** zbiera sa; `GetLiveEventsWL` (objavovanie zápasov, kontrola detailu, záloha) a SignalR detail
  každého LIVE zápasu. Záznamom overené tri po sebe idúce odpovede zoznamu (zmena kurzov, pribudnutý
  a ukončený zápas) a 63 s SignalR prúdu piatich zápasov; živým behom 122 odpovedí zoznamu a 1 470 pushov
  za 6 min, bez chyby.
- Rovnaký zápas môže byť chvíľu v oboch zdrojoch (zápas tesne po začiatku); ID je rovnaké, bridge
  uprednostní LIVE.

## Čerstvosť a obnova

- PRE-MATCH: začiatky prechodov presne po 180 s (14:18:23, 14:21:23), prechod trvá 43–74 s → kurz je pri
  odoslaní starý najviac ~250 s; `max_age` 360 s (2 × cyklus) – jeden vynechaný prechod kurzy vyradí.
  Vek potvrdenia v behu: medián 51,7 s, max 60,4 s (20 s po konci prechodu).
- LIVE: zoznam každé 3 s (každých 15 s, keď sú všetky zápasy pokryté detailom a nič nie je podozrivé),
  detail SignalR pushom (celý zápas pri každej zmene), `max_age` 12 s.
- Výpadok: chyba pozastaví pruh ≥ 10 s a health prejde na `stale` po `max_age`; 401/403 → `blocked`
  bez ďalšieho pokusu (test `test_unusable_states`); `Result 3` → nový token (`test_client_protocol_and_http_post`).
  Ticho SignalR dlhšie ako `KeepAliveTimeout` (20 s), chyba alebo zatvorenie spojenia → zápasy hneď zo zoznamu,
  nové spojenie o 10 s (`test_hub_refused_timeout_stale_and_reconnect`).
- PRE-MATCH a LIVE zoznam: každá odpoveď je úplný stav rozsahu, medzera ani duplicita nemôžu nastať.
  SignalR push je celý nový stav zápasu (duplicita nič nezmení); stratený push odhalí zoznam – nesúlad
  kurzu/stavu/trhu trvajúci ≥ 5 s vráti zápas na zoznam a znovu ho odoberie (`test_update_stream_replay`).
  `resync` → nová snímka (`test_snapshot_delta_removal_resync`). Pred upozornením `refresh()` znovu
  stiahne zápas (`test_refresh_before_alert`).

## Sémantika trhov

- Klasifikované (154 pravidiel, dôkazy v `INTEGRATION.md` a `mapping.RULES`): futbal 19, 20, 21, 23, 24, 25,
  27, 28, 29, 30, 31, 32, 36, 64, 66, 67, 69, 72, 82, 83, 89, 92, 46, 68, 85, 22, 169, 487; hokej 19, 20, 21,
  23, 24, 25, 100, 101, 102, 105, 107–115, 112, 117, 36, 27, 28, 22, 430, 431, 438, 439, 441, 442; basketbal
  13, 19, 24, 25, 67, 83, 182, 183, 184, 185, 188, 64, 81, 68, 69, 70, 71, 85, 89, 187, 189–192, 194, 195,
  243–246, 22, 497, 2370, 2372; hádzaná 19, 20, 21, 23, 24, 25, 27, 28, 46, 64, 66, 67, 68, 69, 81, 82, 83; tenis 2, 6,
  3, 4, 7, 9, 170, 171, 175, 350; stolný tenis 2, 196, 197, 277, 279, 280; volejbal 2, 6, 9, 196, 197, 265,
  266, 27, 350. Kombinované trhy: futbal 42, 43, 44, 46, 77, 78, 247, 248, 484, 485; hádzaná 44, 46; hokej 44;
  basketbal 44, 2370, 2372.
  Známych pravidiel bez trhu v Top-20 záznamoch: basketbal 190, 192, 246 (tvar overený 1./3. štvrťou).
  Obdobie nesie názov typu (`{p}`), európsky handicap čiaru `a:b` (forma výsledku aj číta názov typu),
  intervalové trhy roly výsledkov „od:do“ (reziduálny výber „Iný“ ostáva bez roly), kombinované trhy roly
  „tokeny častí spojené +“ (iba logicky možné výsledky; kurzová konzistencia s marginálmi do 3,1 p. b.).
- Tímový počet v úseku (26. 11. 2026): hokej 430/431 (1. tretina), 438/439 (2.), 441/442 (3.) a basketbal
  194/195 (1. štvrtina) – obdobie z predpony názvu typu, strana z natívneho typu a tím = **presné meno
  zo zápasu** (`mapping.E_PERIOD_TEAM`); v záznamoch 17. 11. 2026 je prvý uvedený tím domáci v 11/11
  (hokej, na typ) a 33/33 (basketbal) trhoch. Ten istý tvar ako tímové počty za zápas (27/28, 184/185),
  preto sa kľúč líši obdobím a nie je zámena so zápasovým počtom (`home_rt_totals_*` vs `home_p1_totals_*`).
- Gemy hráča a počet setov v tenise (26. 11. 2026): 170/171 = gemy prvého/druhého hráča (27/27 trhov prvý
  uvedený, čiara hráča A + B v rozsahu čiar „Celkový počet gemov“ v 11/11 zápasoch, `mapping.E_PLAYER_GAMES`);
  350 = „Počet setov“ nad/pod (rovnaký natívny typ ako volejbal 350, výsledky „Pod/Nad (2.5)“).
- „1. polčas / zápas“ (26. 11. 2026): futbal 46 a hádzaná 46 – 9 výsledkov „Tím 1 / Tím 1“ … „Tím 2 / Tím 2“;
  marginály kombinácií sa rovnajú samostatnému 1. polčasu (64) a zápasu (19) do 3,0 p. b. v 34/34 trhoch
  (`mapping.E_HTFT`). Basketbal 46 ostáva bez významu: remízové kombinácie majú v záznamoch jednotnú cenu
  50,00 (zástupná hodnota) a rozsah „zápas“ pri predĺžení nie je doložený.
- Výsledok a počet bodov v úseku (basketbal 2370/2372, 26. 11. 2026): kombinácia výsledku a počtu
  bodov 1. štvrtiny / 1. polčasu (6 výsledkov); marginály sa rovnajú samostatnému typu 187 / 64 do 1,9 p. b.
  a počtu bodov úseku (243–246 / 69) pri tej istej čiare do 0,2 p. b. v 20/20 trhoch
  (`mapping.E_COMBO_PART_POINTS`). Handicap × počet bodov (2371/2373) sa vyjadriť nedá.
- Rozdiel 1. štvrtiny (basketbal 497, 26. 11. 2026): intervalové roly „Tím 1 o 3+“/„Tím 2 o 3+“/„Iný“ ako
  typ 495, ale štvrtina nemôže mať predĺženie; kurz „Tím 1 o 3+“ je lacnejší než „Tím 2 o 3+“ presne vtedy,
  keď je domáci favorit typu 19 (11/11 trhov).
- Čiary .0/.25/.75: per-kľúč sa neporovnávajú (push/refund); vstupujú iba do párov čiar a pokrytia osi, kde
  sa ráta len plná výhra. Handicap 2-cesta (čl. 11/8/d): stav domácich Δ+H = +0,5 je v texte v rozpore
  (bod 1 výhra vs bod 2 polovičná výhra) a Δ+H = +0,25 pre domácich chýba → `settlement_rules` počíta
  domácu nohu prísne a príležitosť, ktorá stojí na výklade, ide len ako neistá (`tipos_ah_half`).
- Neklasifikované (s `note`): propy hráčov (`ŠH ...`, `Hráč ...` – jednostranné „1+/2+“, žiadna noha
  nevyhrá pri nule), presné skóre/výsledok, rohy/karty (karty Tipos = trestné body 11/8/l, rohy len
  zahrané 14/7), strely/asistencie, 1./posledný strelec, „kto dá gól“, odd/even (`Nepár/Pár`), dvojtip ×
  góly/BTTS (prekrývajúce sa výsledky), polčas/zápas × presný počet (486), multigóly 55 (kurzy nesedia
  s typom 29), presný počet setov 173 (interval v setoch scanner neporovnáva), bodové medzníky 496,
  basketbalové „1. polčas / zápas“ 46, športy bez `mapping.SPORTS` (šípky, baseball, snooker, squash,
  e-futbal). Každý taký trh má `note` s dôvodom a ostáva v Inspectorovi.
- Stávka bez remízy: herný plán ju nedefinuje; klasifikuje sa vo všetkých športoch s remízou pretože
  scanner potrebuje len stavy plnej výhry (tím vyhrá v riadnom čase – čl. 14/2a + 14/7; OT trhy má
  Tipos v názve výslovne „vrátane predlženia“), dôkaz kurzov v záznamoch (DNB < 1/X/2 tej istej
  strany 104/104; hokej: odchýlka podmienenej pravdepodobnosti ±2,5 %, 19 zápasov) v `mapping.E_DNB`.

## Neznáme, medzery a nepodporované

- `events_42.json.gz` (šípky, natívny šport 42): 15 zápasov a 253 trhov sa **zbiera**, ale šport 42 nie je
  v `semantics.SPORTS` scannera, preto je každý trh bez významu a všetkých 15 zápasov vypadne ako
  `sport_unmapped` (0 trhov so sémantikou, 0 do arbitráže). Nie je to chyba mapovania: trhy šípok sú 180-tky,
  legy, framy a zatvorenia – scanner pre ne nemá kľúč ani porovnávací trh inej stávkovky.
- LIVE 64 zápasov / 11 športov, ale len 51 do arbitráže (`live_1.json.gz`): 7 × `sport_unmapped`
  (164 e-futbal, 32 baseball, 42 šípky, 53 snooker, 66 squash – všetky sa zbierajú), 4 × `fixture_suspended`
  (zápas pozastavený, kurz nie je potvrdený) a 2 × `no_engine_markets` (zápas má len trhy, ktoré scanner
  neporovnáva). V `live_2`/`live_3` sú 3 pozastavené, preto je výsledok rovnaký (63 − 7 − 3 − 2 = 51).
  V zozname LIVE chýbajú detailné trhy (`DetailsCount` > počet v zozname), preto LIVE nikdy nepridá
  klasifikované trhy, ktoré nie sú v zozname – tie nosí až SignalR detail.
- Strop počtu SignalR odberov na spojenie neznámy (~70 naraz bez plošného odmietnutia). `R: null` dostávajú
  zápasy, ktoré LIVE zoznam ešte nesie, ale Tipos ich už neponúka (web „Udalosť už nie je aktívna“, overené
  pri 3033578 a 3026294 17. 11. 2026; v starom kóde neúplné 21 min 45 s nepretržite, kým ho zoznam nevyradil,
  resp. 13 min a znova); bez trhu v zozname sú
  `no_offer` (úplné, 0 trhov). 17:03–17:08:40 Tipos odmietal všetky odbery (výpadok session služby, web
  „Chyba otvorenia webu“) – zápasy išli zo zoznamu ako neúplné, detail sa obnovil sám.
- Limit servera pri LIVE zozname každé 3 s, SignalR ~65 KB/s (~235–250 MB/h) a PRE-MATCH ~0,8–1 GB/h overený
  len behmi do 6 minút (0 chýb, 0 × 429/403). Stránka sama volá LIVE zoznam ~každé 2 s.
- Či Tipos zráža daň/poplatok z výhry (vplyv na skutočný zisk surebetu) – NEOVERENÉ (aj `CLAUDE.md`).
- Tenis: skreč = kurz 1,00 (herný plán čl. 14); iné stávkovky môžu postupovať inak.
- Hokej „vrátane predĺženia a nájazdov“: z nájazdov sa započíta len rozhodujúci gól (čl. 14 písm. g) –
  zhoda s významom `totals`/`ah` ostatných zdrojov predpokladaná podľa `markets.py`, nie overená na tikete.
- `DetailCount` občas nesedí so skutočným počtom trhov ani v detaile zápasu (3–4 zápasy v behu).
- Prvý prechod po štarte trvá ~75 s (31 sond typov); dovtedy je PRE-MATCH `syncing`.

## Ako meranie zopakovať

```bash
python -m surebet.ingestion evidence tipos            # tabuľka zo záznamov (musí sedieť s touto stránkou)
python -m surebet.bookmakers.tipos.tests              # testy adaptéra

# živý beh v izolovanom adresári (bez .env, bez Telegramu), ~5 min, potom Ctrl+C
mkdir -p /tmp/tipos-live && cd /tmp/tipos-live
env BOOKMAKERS=tipos INGEST_PORT=18770 TELEGRAM_TOKEN= TELEGRAM_CHAT_ID= \
    TELEGRAM_LIVE_TOKEN= TELEGRAM_LIVE_CHAT_ID= PYTHONPATH=<koreň repozitára> \
    python -m surebet.ingestion serve
python -m surebet.ingestion status                    # v tom istom adresári (ingest_status.json)
python -m surebet.ingestion explain tipos 2968621 --url http://127.0.0.1:18770
```

## Wave 1 – offline rozšírenie klasifikácie, SRL vylúčenie a rýchla vrstva (5. 12. 2026)

Overené výhradne offline nad záznamami vo `fixtures/` (žiadna požiadavka na Tipos, `ACCESS-STOP` zachovaný):

- **Pravidlá klasifikácie:** `154 → 158` pravidiel v `mapping.RULES` (+4 overené pravidlá):
  - futbal `("28", "57")` „Oba tímy skórujú v 1. polčase / 2. polčase“ → `x:1h_btts&2h_btts` (19 trhov v `events_28.json.gz`, 76 kurzov, marginálna odchýlka implikovaných pravdepodobností proti `1h_btts`/`2h_btts` ≤ 1,43 p. b.),
  - basketbal `("5", "755")` / `("5", "756")` „3. štvrtina - <tím> počet bodov“ → `home_q3_pts_totals` / `away_q3_pts_totals` (doložené v `hub_stream.json.gz` 3025507 Ukrajina – Francúzsko),
  - stolný tenis `("43", "692")` „5. set - Body handicap“ → `set5_pts_ah` (doložené v `live_1..3.json.gz` 3032996).
- **Vedome nezaradené (nedostatočný dôkaz vyhodnotenia):** basketbal `("5", "319")` „Bodové rozpätie“ (názov neuvádza predĺženie, no kurzy zodpovedajú OT trhu `183` – nejednoznačný rozsah), basketbal `("5", "46")` „1. polčas / zápas“ (draw stropy 50,0 a nejednoznačnosť RT/OT), tenis/volejbal `12` „1. set a zápas“ (2-cestná kombinácia bez kľúča scannera – doplnená explicitná poznámka `note`). Zbierajú sa naďalej natívne (`Collect all, classify few`).
- **Vylúčenie SRL (Simulated Reality League):** výslovná výnimka z `Collect all, classify few`. V `live_1..3.json.gz` sú doložené 3 SRL zápasy (`3004281`, `3021279`, `3021286` – kategória `Simulovaná realita…` a sufix `SRL`/`(Srl)` u oboch účastníkov), ktoré `bridge` vyradí ako `srl_excluded`. Skutočná slovinská hádzanárska liga `1. SRL` (z `categories.json.gz`) aj pravé e-športy ostávajú zachované.
- **Dynamické `GameIds` rýchlej vrstvy:** odvodené automaticky z `mapping.classified_game_ids(sport_id)` (`28`: 45, `5`: 38, `31`: 30, `54`: 18, `2`: 10, `41`: 10, `43`: 7; spolu 158 pravidiel). Nové overené pravidlo automaticky vstupuje do rýchlej vrstvy bez ručného zoznamu.
- **Neoverené naživo:** správanie väčšej stránky `PAGE=200` voči serveru, reálna podpora gzip/Brotli na IIS 10 (historicky server `Accept-Encoding` ignoroval) a dlhodobé prevádzkové tempo po obnove prístupu (runtime marker `ACCESS-STOP`, povolená proxy trasa).
