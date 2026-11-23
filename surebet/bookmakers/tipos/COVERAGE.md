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
- Klasifikované sú všetky kombinácie, ktoré scanner vie porovnať a Tipos ich ponúka (28 pravidiel
  v 7 športoch); 21 760 zo 134 964 PRE-MATCH trhov má význam, zvyšok sa zbiera s `note`.
- Overené na záznamoch (offline testy) a troch živých behoch (4,5 až 6 min); dlhodobá prevádzka, limity
  servera (LIVE každé 3 s, SignalR ~250 MB/h) a skutočné upozornenia scannera NEOVERENÉ.

## Overené športy, súťaže, zápasy a trhy

Tabuľka a detaily: výstup `python -m surebet.ingestion evidence tipos` (záznamy vo `fixtures/`, Top 20
zápasov na šport + detail zápasu 2968621 + tri po sebe idúce LIVE odpovede + SignalR prúd piatich LIVE
detailov `hub_stream.json.gz`). Záznam je výber – úplnosť dokazuje živý beh v ďalšej sekcii.

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| events_28.json.gz | 20 (0) | 1 | 2 | 4941 | 182 | 33208 (33208) | 832 (10) | 19 / 460 / 977 |
| events_31.json.gz | 20 (0) | 1 | 4 | 1286 | 42 | 3775 (3775) | 316 (7) | 18 / 287 / 610 |
| events_2.json.gz | 20 (0) | 1 | 11 | 491 | 24 | 1657 (1657) | 24 (2) | 12 / 24 / 48 |
| events_5.json.gz | 20 (0) | 1 | 2 | 2527 | 57 | 7941 (7941) | 38 (2) | 19 / 38 / 95 |
| events_41.json.gz | 20 (0) | 1 | 9 | 462 | 24 | 1044 (1044) | 87 (5) | 19 / 87 / 174 |
| events_43.json.gz | 20 (0) | 1 | 2 | 283 | 7 | 566 (566) | 20 (1) | 20 / 20 / 40 |
| events_54.json.gz | 20 (0) | 1 | 4 | 487 | 23 | 1377 (1377) | 17 (1) | 17 / 17 / 51 |
| events_42.json.gz | 15 (0) | 1 | 3 | 253 | 21 | 805 (805) | 0 (0) | 0 / 0 / 0 |
| event_2968621.json.gz | 1 (0) | 1 | 1 | 109 | 40 | 279 (279) | 33 (7) | 1 / 27 / 56 |
| live_1.json.gz | 64 (64) | 11 | 31 | 166 | 31 | 370 (361) | 108 (12) | 49 / 103 / 230 |
| live_2.json.gz | 63 (63) | 10 | 30 | 169 | 31 | 378 (369) | 108 (12) | 49 / 104 / 232 |
| live_3.json.gz | 63 (63) | 10 | 30 | 169 | 31 | 378 (369) | 108 (12) | 49 / 104 / 232 |
| hub_stream.json.gz | 5 (5) | 5 | 5 | 261 | 174 | 686 (657) | 36 (20) | 5 / 30 / 59 |

### events_28.json.gz

- Športy (natívny → scanner): `28` → soccer
- Kľúče trhov v arbitráži: `totals` 102, `ah` 74, `away_totals` 70, `home_totals` 62, `1h_totals` 57, `1h_h2h` 19, `btts` 19, `dc` 19, `dnb` 19, `h2h` 19
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: `unclassified` 4106, `engine_unsupported` 372
- So sémantikou, ale scanner ich neporovnáva: `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 53, `čiara 2.0 nie je polová v povolenom rozsahu (push/refund)` 47, `čiara 3.0 nie je polová v povolenom rozsahu (push/refund)` 26, `čiara 1.25 nie je polová v povolenom rozsahu (push/refund)` 23, `čiara 0.75 nie je polová v povolenom rozsahu (push/refund)` 20, `čiara 0.0 nie je polová v povolenom rozsahu (push/refund)` 19, `čiara 1.75 nie je polová v povolenom rozsahu (push/refund)` 19, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 19, `čiara 2.25 nie je polová v povolenom rozsahu (push/refund)` 18, `čiara 2.75 nie je polová v povolenom rozsahu (push/refund)` 17, `čiara -1.0 nie je polová v povolenom rozsahu (push/refund)` 12, `čiara 5.0 nie je polová v povolenom rozsahu (push/refund)` 9
- Trhy bez sémantiky: 174 typov; najčastejšie (typ, počet, príklad – dôvod): `89` 154× (2. polčas - Počet gólov – typ trhu nie je overený), `22` 150× (Handicap 0:1 – typ trhu nie je overený), `68` 84× (1. polčas - Handicap – typ trhu nie je overený), `85` 83× (2. polčas - Handicap – typ trhu nie je overený), `3146` 77× (ŠH - hráč dostane kartu (vrátane predĺženia) – typ trhu nie je overený), `169` 76× (1. polčas - Handicap 0:1 – typ trhu nie je overený), `2329` 76× (ŠH - góly hráča (vrátane predĺženia) – typ trhu nie je overený), `44` 76× (1x2 a celkový počet gólov – typ trhu nie je overený), `484` 76× (1. polčas / zápas a počet gólov – typ trhu nie je overený), `487` 76× (2. polčas - Handicap 0:1 – typ trhu nie je overený), `54` 76× (Dvojtip a počet gólov – typ trhu nie je overený), `2328` 74× (ŠH - asistencie hráča (vrátane predĺženia) – typ trhu nie je overený)

### events_31.json.gz

- Športy (natívny → scanner): `31` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 101, `rt_ah` 58, `totals` 42, `ah` 40, `dc` 18, `h2h_regtime` 18, `h2h` 10
- Vyradené zápasy: `no_participants` 2
- Vyradené trhy: `unclassified` 967, `engine_unsupported` 29
- So sémantikou, ale scanner ich neporovnáva: `čiara 5.0 nie je polová v povolenom rozsahu (push/refund)` 12, `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 10, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 5, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 2
- Trhy bez sémantiky: 35 typov; najčastejšie (typ, počet, príklad – dôvod): `22` 96× (Handicap 0:1 – typ trhu nie je overený), `27` 92× (Slovan Bratislava celkový počet gólov – góly/body jedného tímu: scanner ich porovnáva len vo futbale), `28` 91× (Banská Bystrica celkový počet gólov – góly/body jedného tímu: scanner ich porovnáva len vo futbale), `105` 54× (1. tretina – typ trhu nie je overený), `110` 54× (1. tretina - Obaja dajú gól – typ trhu nie je overený), `112` 54× (1. tretina - Stávka bez remízy – typ trhu nie je overený), `116` 54× (1. tretina - Nepár/Pár (počet gólov) – typ trhu nie je overený), `117` 54× (1. tretina - Dvojtip – typ trhu nie je overený), `106` 42× (1. tretina - 1. gól – typ trhu nie je overený), `111` 42× (1. tretina - Posledný dá gól – typ trhu nie je overený), `104` 18× (Tretina s najviac gólmi – typ trhu nie je overený), `107` 18× (1. tretina - Počet gólov – typ trhu nie je overený)

### events_2.json.gz

- Športy (natívny → scanner): `2` → tennis
- Kľúče trhov v arbitráži: `h2h` 12, `set1_h2h` 12
- Vyradené zápasy: `no_participants` 8
- Vyradené trhy: `unclassified` 459
- Trhy bez sémantiky: 22 typov; najčastejšie (typ, počet, príklad – dôvod): `4` 84× (Celkový počet gemov – typ trhu nie je overený), `3` 66× (Gemy - Handicap – typ trhu nie je overený), `7` 53× (1. set - Počet gemov – typ trhu nie je overený), `175` 29× (1. set - Gemy handicap – typ trhu nie je overený), `170` 27× (Zverev, Alexander počet gemov – typ trhu nie je overený), `171` 27× (Shelton, Ben počet gemov – typ trhu nie je overený), `9` 24× (Sety - Handicap – typ trhu nie je overený), `10` 12× (Zverev, Alexander vyhrá set – typ trhu nie je overený), `11` 12× (Shelton, Ben vyhrá set – typ trhu nie je overený), `12` 12× (1. set a zápas – typ trhu nie je overený), `173` 12× (Presný počet setov – typ trhu nie je overený), `177` 12× (Zverev, Alexander vyhrá presne 1 set – typ trhu nie je overený)

### events_5.json.gz

- Športy (natívny → scanner): `5` → basketball
- Kľúče trhov v arbitráži: `h2h` 19, `h2h_regtime` 19
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: `unclassified` 2481
- Trhy bez sémantiky: 54 typov; najčastejšie (typ, počet, príklad – dôvod): `183` 245× (Počet bodov (vrátane predĺženia) – typ trhu nie je overený), `182` 237× (Handicap (vrátane predĺženia) – typ trhu nie je overený), `3168` 146× (ŠH - Bacon, Dwayne počet bodov (vrátane predĺženia) – typ trhu nie je overený), `3170` 146× (ŠH - body hráča (vrátane predĺženia)  – typ trhu nie je overený), `69` 113× (1. polčas - Počet bodov – typ trhu nie je overený), `3173` 108× (ŠH - doskoky hráča (vrátane predĺženia) – typ trhu nie je overený), `3179` 108× (ŠH - Bacon, Dwayne počet doskokov (vrátane predĺženia) – typ trhu nie je overený), `3177` 103× (ŠH - úspešné 3-bodové pokusy hráča (vrátane predĺženia) – typ trhu nie je overený), `3180` 103× (ŠH - Bacon, Dwayne počet úspešných 3-bodových pokusov (vrátane predĺženia) – typ trhu nie je overený), `2328` 85× (ŠH - asistencie hráča (vrátane predĺženia) – typ trhu nie je overený), `3178` 85× (ŠH - Bacon, Dwayne počet asistencií (vrátane predĺženia) – typ trhu nie je overený), `68` 73× (1. polčas - Handicap – typ trhu nie je overený)

### events_41.json.gz

- Športy (natívny → scanner): `41` → volleyball
- Kľúče trhov v arbitráži: `sets_ah` 20, `h2h` 19, `set1_h2h` 19, `pts_totals` 17, `sets_totals` 12
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: `unclassified` 374
- Trhy bez sémantiky: 19 typov; najčastejšie (typ, počet, príklad – dôvod): `265` 57× (1. set - Body handicap – typ trhu nie je overený), `266` 48× (1. set - Počet bodov – typ trhu nie je overený), `6` 38× (2. set - Víťaz – názov typu trhu nesedí s pravidlom), `173` 19× (Presný počet setov – typ trhu nie je overený), `267` 19× (1. set - Nepár/Pár (počet bodov) – typ trhu nie je overený), `270` 19× (BK Tromso vyhrá presne 2 sety – typ trhu nie je overený), `271` 19× (VC Lorentzweiler vyhrá presne 2 sety – typ trhu nie je overený), `5` 19× (Presný výsledok – typ trhu nie je overený), `10` 16× (BK Tromso vyhrá set – typ trhu nie je overený), `11` 16× (VC Lorentzweiler vyhrá set – typ trhu nie je overený), `196` 16× (Body - Handicap – typ trhu nie je overený), `268` 16× (Bude sa hrať 4. set – typ trhu nie je overený)

### events_43.json.gz

- Športy (natívny → scanner): `43` → tabletennis
- Kľúče trhov v arbitráži: `h2h` 20
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 263
- Trhy bez sémantiky: 6 typov; najčastejšie (typ, počet, príklad – dôvod): `279` 60× (1. set - Body handicap – typ trhu nie je overený), `280` 60× (1. set - Počet bodov – typ trhu nie je overený), `197` 52× (Celkový počet bodov – typ trhu nie je overený), `196` 51× (Body - Handicap – typ trhu nie je overený), `277` 20× (1. set – typ trhu nie je overený), `278` 20× (1. set - Nepár/Pár (počet bodov) – typ trhu nie je overený)

### events_54.json.gz

- Športy (natívny → scanner): `54` → handball
- Kľúče trhov v arbitráži: `h2h_regtime` 17
- Vyradené zápasy: `no_participants` 3
- Vyradené trhy: `unclassified` 467
- Trhy bez sémantiky: 21 typov; najčastejšie (typ, počet, príklad – dôvod): `25` 47× (Celkový počet gólov – typ trhu nie je overený), `24` 45× (Handicap – typ trhu nie je overený), `27` 45× (Aalborg celkový počet gólov – góly/body jedného tímu: scanner ich porovnáva len vo futbale), `28` 45× (Füchse Berlin celkový počet gólov – góly/body jedného tímu: scanner ich porovnáva len vo futbale), `68` 45× (1. polčas - Handicap – typ trhu nie je overený), `20` 15× (Dvojtip – typ trhu nie je overený), `21` 15× (Stávka bez remízy – stávka bez remízy: herný plán ju nedefinuje, legacy pravidlo existuje len pre futbal), `23` 15× (Víťazný rozdiel – typ trhu nie je overený), `33` 15× (Nepár/Pár (počet gólov) – typ trhu nie je overený), `44` 15× (1x2 a celkový počet gólov – typ trhu nie je overený), `46` 15× (1. polčas / zápas – typ trhu nie je overený), `50` 15× (Polčas s viac gólmi – typ trhu nie je overený)

### events_42.json.gz

- Športy (natívny → scanner): `42` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 15
- Vyradené trhy: –

### event_2968621.json.gz

- Športy (natívny → scanner): `31` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 8, `rt_ah` 7, `totals` 5, `ah` 4, `dc` 1, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 76, `engine_unsupported` 6
- So sémantikou, ale scanner ich neporovnáva: `čiara 5.0 nie je polová v povolenom rozsahu (push/refund)` 2, `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 2, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 34 typov; najčastejšie (typ, počet, príklad – dôvod): `27` 7× (Slovan Bratislava celkový počet gólov – góly/body jedného tímu: scanner ich porovnáva len vo futbale), `22` 6× (Handicap 0:1 – typ trhu nie je overený), `28` 6× (Banská Bystrica celkový počet gólov – góly/body jedného tímu: scanner ich porovnáva len vo futbale), `105` 3× (1. tretina – typ trhu nie je overený), `106` 3× (1. tretina - 1. gól – typ trhu nie je overený), `110` 3× (1. tretina - Obaja dajú gól – typ trhu nie je overený), `111` 3× (1. tretina - Posledný dá gól – typ trhu nie je overený), `112` 3× (1. tretina - Stávka bez remízy – typ trhu nie je overený), `116` 3× (1. tretina - Nepár/Pár (počet gólov) – typ trhu nie je overený), `117` 3× (1. tretina - Dvojtip – typ trhu nie je overený), `430` 3× (1. tretina - Slovan Bratislava počet gólov – typ trhu nie je overený), `431` 3× (1. tretina - Banská Bystrica počet gólov – typ trhu nie je overený)

### live_1.json.gz

- Športy (natívny → scanner): `164` → NEZMAPOVANÝ, `2` → tennis, `28` → soccer, `31` → icehockey, `32` → NEZMAPOVANÝ, `41` → volleyball, `42` → NEZMAPOVANÝ, `43` → tabletennis, `5` → basketball, `53` → NEZMAPOVANÝ, `66` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `h2h` 42, `ah` 26, `totals` 21, `h2h_regtime` 6, `set1_h2h` 3, `rt_ah` 2, `rt_totals` 2, `dc` 1
- Vyradené zápasy: `sport_unmapped` 7, `fixture_suspended` 4, `no_engine_markets` 4
- Vyradené trhy: `unclassified` 45, `engine_unsupported` 5
- So sémantikou, ale scanner ich neporovnáva: `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 3, `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 2
- Trhy bez sémantiky: 11 typov; najčastejšie (typ, počet, príklad – dôvod): `196` 8× (Body - Handicap – typ trhu nie je overený), `4` 8× (Celkový počet gemov – typ trhu nie je overený), `24` 6× (Handicap – typ trhu nie je overený), `277` 6× (2. set – typ trhu nie je overený), `6` 6× (2. set - Víťaz – názov typu trhu nesedí s pravidlom), `25` 4× (Celkový počet bodov – typ trhu nie je overený), `33` 2× (Nepár/Pár (počet bodov) – typ trhu nie je overený), `496` 2× (140. bod (vrátane predĺženia) – typ trhu nie je overený), `349` 1× (3. set - Prvý vyhrá 2 gemov – typ trhu nie je overený), `421` 1× (5. set - Prvý dosiahne 10 bodov – typ trhu nie je overený), `692` 1× (5. set - Body handicap – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 64
- Menej trhov, než stávkovka uvádza: [{'fixture': '3019423', 'declared': 119, 'collected': 3}, {'fixture': '3019421', 'declared': 119, 'collected': 3}, {'fixture': '3007974', 'declared': 119, 'collected': 3}, {'fixture': '3017299', 'declared': 114, 'collected': 3}, {'fixture': '3025115', 'declared': 67, 'collected': 3}, {'fixture': '3031815', 'declared': 53, 'collected': 3}, {'fixture': '3031810', 'declared': 53, 'collected': 3}, {'fixture': '3028854', 'declared': 53, 'collected': 3}, {'fixture': '3007979', 'declared': 53, 'collected': 3}, {'fixture': '3007976', 'declared': 53, 'collected': 3}]

### live_2.json.gz

- Športy (natívny → scanner): `164` → NEZMAPOVANÝ, `2` → tennis, `28` → soccer, `31` → icehockey, `32` → NEZMAPOVANÝ, `41` → volleyball, `43` → tabletennis, `5` → basketball, `53` → NEZMAPOVANÝ, `66` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `h2h` 42, `ah` 26, `totals` 22, `h2h_regtime` 6, `set1_h2h` 3, `rt_ah` 2, `rt_totals` 2, `dc` 1
- Vyradené zápasy: `sport_unmapped` 7, `no_engine_markets` 4, `fixture_suspended` 3
- Vyradené trhy: `unclassified` 45, `engine_unsupported` 4
- So sémantikou, ale scanner ich neporovnáva: `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 2, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 2
- Trhy bez sémantiky: 11 typov; najčastejšie (typ, počet, príklad – dôvod): `196` 8× (Body - Handicap – typ trhu nie je overený), `4` 8× (Celkový počet gemov – typ trhu nie je overený), `24` 6× (Handicap – typ trhu nie je overený), `277` 6× (2. set – typ trhu nie je overený), `6` 6× (2. set - Víťaz – názov typu trhu nesedí s pravidlom), `25` 4× (Celkový počet bodov – typ trhu nie je overený), `33` 2× (Nepár/Pár (počet bodov) – typ trhu nie je overený), `496` 2× (140. bod (vrátane predĺženia) – typ trhu nie je overený), `349` 1× (3. set - Prvý vyhrá 2 gemov – typ trhu nie je overený), `421` 1× (5. set - Prvý dosiahne 10 bodov – typ trhu nie je overený), `692` 1× (5. set - Body handicap – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 63
- Menej trhov, než stávkovka uvádza: [{'fixture': '3019423', 'declared': 119, 'collected': 3}, {'fixture': '3019421', 'declared': 119, 'collected': 3}, {'fixture': '3007974', 'declared': 119, 'collected': 3}, {'fixture': '3017299', 'declared': 114, 'collected': 3}, {'fixture': '3025115', 'declared': 67, 'collected': 3}, {'fixture': '3031815', 'declared': 53, 'collected': 3}, {'fixture': '3031810', 'declared': 53, 'collected': 3}, {'fixture': '3028854', 'declared': 53, 'collected': 3}, {'fixture': '3007979', 'declared': 53, 'collected': 3}, {'fixture': '3007976', 'declared': 53, 'collected': 3}]

### live_3.json.gz

- Športy (natívny → scanner): `164` → NEZMAPOVANÝ, `2` → tennis, `28` → soccer, `31` → icehockey, `32` → NEZMAPOVANÝ, `41` → volleyball, `43` → tabletennis, `5` → basketball, `53` → NEZMAPOVANÝ, `66` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `h2h` 42, `ah` 26, `totals` 22, `h2h_regtime` 6, `set1_h2h` 3, `rt_ah` 2, `rt_totals` 2, `dc` 1
- Vyradené zápasy: `sport_unmapped` 7, `no_engine_markets` 4, `fixture_suspended` 3
- Vyradené trhy: `unclassified` 45, `engine_unsupported` 4
- So sémantikou, ale scanner ich neporovnáva: `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 2, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 2
- Trhy bez sémantiky: 11 typov; najčastejšie (typ, počet, príklad – dôvod): `196` 8× (Body - Handicap – typ trhu nie je overený), `4` 8× (Celkový počet gemov – typ trhu nie je overený), `24` 6× (Handicap – typ trhu nie je overený), `277` 6× (2. set – typ trhu nie je overený), `6` 6× (2. set - Víťaz – názov typu trhu nesedí s pravidlom), `25` 4× (Celkový počet bodov – typ trhu nie je overený), `33` 2× (Nepár/Pár (počet bodov) – typ trhu nie je overený), `496` 2× (140. bod (vrátane predĺženia) – typ trhu nie je overený), `349` 1× (3. set - Prvý vyhrá 2 gemov – typ trhu nie je overený), `421` 1× (5. set - Prvý dosiahne 10 bodov – typ trhu nie je overený), `692` 1× (5. set - Body handicap – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 63
- Menej trhov, než stávkovka uvádza: [{'fixture': '3019423', 'declared': 119, 'collected': 3}, {'fixture': '3019421', 'declared': 119, 'collected': 3}, {'fixture': '3007974', 'declared': 119, 'collected': 3}, {'fixture': '3017299', 'declared': 114, 'collected': 3}, {'fixture': '3025115', 'declared': 67, 'collected': 3}, {'fixture': '3031815', 'declared': 53, 'collected': 3}, {'fixture': '3031810', 'declared': 53, 'collected': 3}, {'fixture': '3028854', 'declared': 53, 'collected': 3}, {'fixture': '3007979', 'declared': 53, 'collected': 3}, {'fixture': '3007976', 'declared': 53, 'collected': 3}]

### hub_stream.json.gz

- Športy (natívny → scanner): `2` → tennis, `28` → soccer, `31` → icehockey, `41` → volleyball, `5` → basketball
- Kľúče trhov v arbitráži: `h2h` 5, `home_totals` 4, `ah` 3, `away_totals` 3, `totals` 3, `dc` 2, `h2h_regtime` 2, `rt_totals` 2, `set1_h2h` 2, `btts` 1, `dnb` 1, `pts_totals` 1, `rt_ah` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 225, `engine_unsupported` 6
- So sémantikou, ale scanner ich neporovnáva: `čiara -3.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara -4.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 2.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 3.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 149 typov; najčastejšie (typ, počet, príklad – dôvod): `3` 9× (Gemy - Handicap – typ trhu nie je overený), `4` 9× (Celkový počet gemov – typ trhu nie je overený), `24` 5× (Handicap – typ trhu nie je overený), `245` 4× (3. štvrtina - Počet bodov – typ trhu nie je overený), `54` 4× (Dvojtip a počet gólov – typ trhu nie je overený), `170` 3× (Fils, Arthur počet gemov – typ trhu nie je overený), `171` 3× (Jodar, Rafael počet gemov – typ trhu nie je overený), `191` 3× (3. štvrtina - Handicap – typ trhu nie je overený), `211` 3× (Rohy - Handicap – typ trhu nie je overený), `212` 3× (Počet rohov – typ trhu nie je overený), `25` 3× (Celkový počet bodov – typ trhu nie je overený), `27` 3× (Ukrajina celkový počet bodov – góly/body jedného tímu: scanner ich porovnáva len vo futbale)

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

- Klasifikované (28 pravidiel, dôkazy v `INTEGRATION.md` a `mapping.RULES`): futbal 19, 20, 21, 24, 25,
  27, 28, 36, 64, 69; hokej 19, 20, 24, 25, 100, 101, 102; basketbal 13, 19; hádzaná 19; tenis 2, 6 (len
  „1. set - Víťaz“); stolný tenis 2; volejbal 2, 6 (1. set), 9, 197, 350. To sú všetky kombinácie
  `semantics.RULES`, ktoré Tipos ponúka; každé pravidlo má v testoch skutočný zaznamenaný trh.
- Čiary .0/.25/.75 sú klasifikované, ale scanner ich neporovnáva (`engine_unsupported`, push/refund).
- Neklasifikované (s `note`): najčastejšie 2. polčas, handicap 0:1 (trojcestný), 1. polčas – handicap,
  tretiny v hokeji, basketbal body/handicap (aj „vrátane predĺženia“), tenisové gemy, volejbal 2./3. set,
  hráčske štatistiky (ŠH …), tímové góly mimo futbalu. Scanner pre ne nemá kľúč; na zaradenie treba
  nový kľúč v `markets.py`/`semantics.py` a overenie pravidiel u všetkých zdrojov.
- Stávka bez remízy (futbal 21) má iba legacy dôkaz (`surebet/providers/tipos.py:299`) – herný plán ju
  nedefinuje. Hokejová a hádzanárska DNB sa preto neklasifikuje (`KNOWN_UNMAPPED`).

## Neznáme, medzery a nepodporované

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
