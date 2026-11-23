# Tipos – pokrytie

Posledné meranie: 17. 11. 2026 · zdroj čísel: záznamy vo fixtures (14:06 SEČ) a živý beh 4 min 27 s
(14:18:23–14:22:50 SEČ, `python -m surebet.ingestion serve`, `BOOKMAKERS=tipos`, predvolené
`TIPOS_CYCLE_SEC=180`, `TIPOS_MIN_INTERVAL=1.0`, `TIPOS_LIVE_SEC=3`, izolovaný adresár bez `.env`)

## Zhrnutie

- PRE-MATCH je úplný voči tomu, čo stávkovka sama deklaruje: živý beh zozbieral 31/31 športov,
  1 801/1 801 zápasov (`UnpaginatedEventCount`) a 132 975 zo 132 978 trhov (`DetailCount`); zvyšné 3 trhy
  chýbajú aj v detaile zápasu (nezhoda servera, nie adaptéra).
- LIVE zbiera všetky LIVE zápasy (59/59), ale len hlavné trhy zo zoznamu: 158 z 1 639 trhov, ktoré web
  uvádza. Úplný LIVE detail (SignalR `livehub`) nie je implementovaný – známa medzera v `Coverage.gaps`.
- Klasifikované sú všetky kombinácie, ktoré scanner vie porovnať a Tipos ich ponúka (28 pravidiel
  v 7 športoch); 21 934 zo 132 975 PRE-MATCH trhov má význam, zvyšok sa zbiera s `note`.
- Overené na záznamoch (offline testy) a 4,5-minútovým živým behom; dlhodobá prevádzka, limity servera
  pri LIVE každé 3 s a skutočné upozornenia scannera NEOVERENÉ.

## Overené športy, súťaže, zápasy a trhy

Tabuľka a detaily: výstup `python -m surebet.ingestion evidence tipos` (záznamy vo `fixtures/`, Top 20
zápasov na šport + detail zápasu 2968621 + tri po sebe idúce LIVE odpovede). Záznam je výber – úplnosť
dokazuje živý beh v ďalšej sekcii.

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

Živý beh (17. 11. 2026, 4 min 27 s, čísla z `ingest_status.json` a `RemoteAdapter` + `testkit.prices`):

| Zdroj | Športy | Súťaže | Zápasy (deklarované) | Trhy (deklarované) | Výbery | Trhy so sémantikou | Do arbitráže: zápasy / kľúče / kurzy |
|---|---|---|---|---|---|---|---|
| PRE-MATCH, 1. prechod | 31 (31) | 371 | 1 803 (1 803) | 133 001 (133 004) | 574 569 | 21 934 | – |
| PRE-MATCH, 2. prechod | 31 (31) | 371 | 1 801 (1 801) | 132 975 (132 978) | 574 654 | – | 1 238 / 15 135 / 32 206 |
| LIVE (po 81 odpovediach) | 8 (8) | 27 | 59 (59) | 158 (1 639) | 354 | – | 47 / 99 / 221 |

Kľúče v arbitráži (živý beh, PRE-MATCH): `totals` 3 128, `ah` 2 122, `home_totals` 1 694, `away_totals` 1 564,
`1h_totals` 1 282, `h2h` 1 145, `rt_totals` 973, `dc` 608, `rt_ah` 559, `dnb` 445, `btts` 442, `1h_h2h` 436,
`h2h_regtime` 435, `set1_h2h` 227, `pts_totals` 37, `sets_ah` 24, `sets_totals` 14.
LIVE: `h2h` 41, `ah` 28, `totals` 21, `h2h_regtime` 3, `set1_h2h` 3, `dc` 2, `rt_ah` 1.
Zvyšných 563 PRE-MATCH zápasov nejde do arbitráže: nezmapované športy (`sport_unmapped`), dlhodobé
stávky bez súperov (`no_participants`) alebo zápasy bez porovnateľného trhu.

## Dôkazy úplnosti

| Krok | Dôkaz |
|---|---|
| Športy | katalóg `GetWebStandardCategories` – 31 športov s ponukou stiahnutých, `pending.sports = 0`; vynechaných 6 `IsVirtual` skratiek sú duplikáty skutočných športov (rovnaké zápasy pod iným ID) |
| Zápasy | stránkovanie po 100 až po `UnpaginatedEventCount`; súčet 1 801 = 1 801 zozbieraných (1. prechod 1 803 = 1 803) |
| Trhy zápasu | `GetWebStandardEvents` so `GameIds` = zjednotenie všetkých typov (333) vráti pri zápase 2968621 tých istých 109 trhov ako detail `GetWebStandardEventExt` a ako `DetailCount`; v behu 132 975 / 132 978 `DetailCount` |
| Typy trhov | bez `GameIds` server posiela len hlavný trh; s typmi len vlastného športu chýbal „Zápas“ amerického futbalu → zjednotenie naprieč športmi; nový typ v `AvailableGames` spustí nové stiahnutie športu (test `test_paging_and_new_market_types`) |
| Zrušené zápasy | odstránia sa len po úplnom prechode športu (test `test_snapshot_delta_removal_resync`, neúplný šport nič neodstráni) |
| LIVE zápasy | jeden zoznam `GetLiveEventsWL` so všetkými LIVE zápasmi všetkých športov; žiadne stránkovanie |
| LIVE trhy | NEÚPLNÉ: `DetailsCount` 1 639 vs. 158 zozbieraných; `complete=False` na každom LIVE zápase |
| Nezávislé porovnanie | počty zápasov v HAR (hokej 173 = `UnpaginatedEventCount` 173, 12. 11. 2026) sedia s tým, čo zobrazuje web; vizuálne porovnanie počtov na webe so živým behom NEOVERENÉ |

## Dostupné verzus zbierané

| Ponuka Tipos | Zbiera sa? | Prečo |
|---|---|---|
| všetky PRE-MATCH športy, súťaže, zápasy | áno | katalóg + stránkovanie |
| všetky PRE-MATCH typy trhov (333 v behu), vrátane hráčskych štatistík | áno | `GameIds` = zjednotenie |
| propagačné skratky katalógu (`IsVirtual=1`, 6×) | nie | duplikáty skutočných športov |
| dlhodobé stávky (víťaz súťaže) | áno, bez `home/away` | bridge ich vyradí (`no_participants`) |
| LIVE zápasy, hlavné trhy | áno | `GetLiveEventsWL` |
| LIVE ostatné trhy (detail) | nie | len SignalR `livehub`; vedomá medzera (`Coverage.gaps`) |
| vlastné kombinácie (`CanCustomBet`), Tip dňa, super kurzy | nie | nie sú to trhy jedného zápasu |
| šípky, baseball, e-futbal (164) a ďalšie športy bez pravidiel | áno, `sport=None` | scanner ich neporovnáva |
| `TIPOS_LIVE_SEC=0` | LIVE sa nezbiera | uvedené v `Coverage.gaps` |

## PREMATCH a LIVE

- **PRE-MATCH:** zbiera sa; `GetWebStandardEvents` po športoch. Záznamom overené mapovanie 8 športov
  (Top 20 zápasov), živým behom dva úplné prechody celej ponuky (74 s s objavovaním typov, 43 s bez neho;
  ~40 MB a 72 resp. 41 stránok na prechod, všetky HTTP 200).
- **LIVE:** zbiera sa; `GetLiveEventsWL` každé 3 s. Záznamom overené tri po sebe idúce odpovede (zmena
  kurzov, pribudnutý a ukončený zápas), živým behom 81 odpovedí za 243 s (priemerný odstup 2,98 s,
  8,7 MB, ~107 KB/odpoveď), bez chyby.
- Rovnaký zápas môže byť chvíľu v oboch zdrojoch (zápas tesne po začiatku); ID je rovnaké, bridge
  uprednostní LIVE.

## Čerstvosť a obnova

- PRE-MATCH: začiatky prechodov presne po 180 s (14:18:23, 14:21:23), prechod trvá 43–74 s → kurz je pri
  odoslaní starý najviac ~250 s; `max_age` 360 s (2 × cyklus) – jeden vynechaný prechod kurzy vyradí.
  Vek potvrdenia v behu: medián 51,7 s, max 60,4 s (20 s po konci prechodu).
- LIVE: odstup 2,98 s, vek potvrdenia 2,0 s, `max_age` 12 s.
- Výpadok: chyba pozastaví pruh ≥ 10 s a health prejde na `stale` po `max_age`; 401/403 → `blocked`
  bez ďalšieho pokusu (test `test_unusable_states`); `Result 3` → nový token (`test_client_protocol_and_http_post`).
- Medzera ani duplicita nemôžu nastať: neexistuje prúd delt, každá odpoveď je úplný stav rozsahu.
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

### Profily vyhodnotenia stávok (D5 fáza 2, `surebet/settlement_profiles.py`)

| Šport | Rodina | Doložené faktory | Dôkaz |
|---|---|---|---|
| tenis | h2h | retirement: **at_odds** (skreč = kurz 1,00), player_not_starting: neznáme, min_duration: neznáme | `INTEGRATION.md:127,137,182` (herný plán čl. 11, 14 písm. b, čl. 14); rev. 2026-11-18 |
| stolný tenis | h2h | retirement: **at_odds**, player_not_starting: neznáme, min_duration: neznáme | `INTEGRATION.md:127,137,182`; rev. 2026-11-18 |
| hokej | h2h | regulation_vs_overtime: neznáme (rodina mieša h2h vrátane predĺženia aj h2h_regtime) | `INTEGRATION.md:127,137` (typy 19, 100–102); rev. 2026-11-18 |
| hokej | crossot | regulation_vs_overtime: **overtime**, postponement: neznáme | `INTEGRATION.md:137` („vrátane predĺženia a nájazdov“, čl. 14 písm. g); rev. 2026-11-18 |
| basketbal | h2h | regulation_vs_overtime: neznáme (typ 19 riadnyčas vs. typ 13 vrátane predĺženia) | `INTEGRATION.md:127,138`; rev. 2026-11-18 |
| hádzaná | h2h | regulation_vs_overtime: neznáme (riadny čas doložený, predĺženie nie) | `INTEGRATION.md:127` (čl. 11); rev. 2026-11-18 |
| futbal | h2h | postponement: neznáme, regulation_vs_overtime: **regulation** | `INTEGRATION.md:127` (typ 19, čl. 11 + 14 písm. a); rev. 2026-11-18 |
| futbal | dc | regulation_vs_overtime: **regulation**, postponement: neznáme | `INTEGRATION.md:127` (typ 20, čl. 11); rev. 2026-11-18 |
| futbal | dnb | regulation_vs_overtime: **regulation**, postponement: neznáme | `INTEGRATION.md:129` (typ 21, legacy kód); rev. 2026-11-18 |
| futbal | totals | regulation_vs_overtime: **regulation**, postponement: neznáme | `INTEGRATION.md:131` (typ 25, čl. 14 góly len v riadnom čase); rev. 2026-11-18 |
| futbal | ah | regulation_vs_overtime: **regulation**, postponement: neznáme | `INTEGRATION.md:130` (typ 24, čl. 11 písm. c/d); rev. 2026-11-18 |
| futbal | btts | postponement: neznáme | `INTEGRATION.md:133` (typ 36, čl. 11 písm. h); rev. 2026-11-18 |

Jeden faktor Tiposu je doložený jednoznačne (skreč tenisu/stolného tenisu = kurz 1,00 a hokej
vrátane predĺženia), všetky ostatné zostávajú neznáme, takže každý pár je `unverified` (žiadne
schválenie `APPROVALS` zatiaľ neexistuje). Detaily: `docs/settlement-profiles.md`.

## Neznáme, medzery a nepodporované

- LIVE detail cez SignalR (`subscribeToEventDetail`) – neimplementované, limity odberov neznáme.
- Limit servera pri LIVE každé 3 s a PRE-MATCH ~0,8 GB/h overený len 4,5 minúty (0 chýb, 0 × 429/403).
  Stránka sama volá LIVE zoznam ~každé 2 s.
- Či Tipos zráža daň/poplatok z výhry (vplyv na skutočný zisk surebetu) – NEOVERENÉ (aj `CLAUDE.md`).
- Tenis: skreč = kurz 1,00 (herný plán čl. 14); iné stávkovky môžu postupovať inak.
- Hokej „vrátane predĺženia a nájazdov“: z nájazdov sa započíta len rozhodujúci gól (čl. 14 písm. g) –
  zhoda s významom `totals`/`ah` ostatných zdrojov predpokladaná podľa `markets.py`, nie overená na tikete.
- `DetailCount` občas nesedí so skutočným počtom trhov ani v detaile zápasu (3 zápasy v behu).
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
