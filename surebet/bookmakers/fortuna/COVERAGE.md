# Fortuna – pokrytie

Posledné meranie: 17. 11. 2026 · zdroj čísel: záznamy vo `surebet/fortuna/fixtures` cez `python -m surebet.ingestion evidence fortuna`; reálne veky obnovy len z browser behu v `docs/fortuna-spustenie.md` §13 (15. 11. 2026)

## Zhrnutie

Zaznamenané odpovede dokazujú, že adaptér vie rozparsovať a normalizovať tri športy (futbal `ufo:sprt:00`, hokej `ufo:sprt:0w` a jeden nezmapovaný `ufo:sprt:35`), že nič nezahadzuje ticho (každý trh má `semantics` alebo `note`) a že veľký detail (1 706 trhov / 2 796 výsledkov) prejde celý vrátane LIVE prehratia WS. Význam (Semantics) má užšia množina trhov: 5 hokejových typov, 10 futbalových typov prenesených z produkčného `surebet/providers/fortuna.py` (1X2, 1. polčas, dvojtip, bez remízy, góly, góly v 1. polčase, góly domácich/hostí, oba dajú gól, handicap) a pravidlá podľa presného názvu; z 1 706 trhov golden futbalového detailu ide do arbitráže 27 trhov (56 kurzov), 38 trhov má význam a 11 z nich scanner nevie porovnať (celé čiary = push). Slovo „úplné“ sa použiť nedá: žiadny deklarovaný rozsah stávkovky nie je porovnaný so zozbieranou reálnou ponukou a záznamy pokrývajú len tri športy, preto dokazujú parsovanie, normalizáciu a vedomie straty, nie plošné pokrytie Fortuny. Reálne čísla o čerstvosti a pokrytí existujú len pre browser zber z 15. 11. 2026 (docs §13); správanie natívneho REST/WS adaptéra voči reálnej stránke je NEOVERENÉ.

## Overené športy, súťaže, zápasy a trhy

Výstup `./venv/bin/python -m surebet.ingestion evidence fortuna` (bez ručných úprav):

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| detail_1xn-014.json.gz | 1 (0) | 1 | 1 | 1706 | 193 | 2796 (2791) | 38 (10) | 1 / 27 / 56 |
| detail_1xn-022.json | 1 (0) | 1 | 1 | 166 | 55 | 418 (418) | 20 (5) | 1 / 17 / 36 |
| detail_1xn-027.json | 1 (0) | 1 | 1 | 214 | 95 | 612 (607) | 38 (10) | 1 / 27 / 54 |
| detail_live_1xn-28z.json | 1 (1) | 1 | 1 | 26 | 11 | 57 (57) | 23 (8) | 1 / 15 / 32 |
| detail_1xn-0bo.json[1371] | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 11 (5) | 1 / 9 / 20 |
| detail_1xn-0bo.json[896] | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 11 (5) | 1 / 9 / 20 |
| overview_prematch.json | 59 (0) | 1 | 9 | 177 | 4 | 472 (466) | 177 (4) | 59 / 176 / 464 |
| overview_live.json | 5 (3) | 2 | 5 | 9 | 6 | 21 (21) | 6 (3) | 2 / 6 / 14 |
| overview_batching.json[1] | 1 (0) | 1 | 1 | 3 | 3 | 8 (8) | 3 (3) | 1 / 3 / 8 |
| overview_batching.json[2] | 1 (0) | 1 | 1 | 3 | 3 | 8 (8) | 3 (3) | 1 / 3 / 8 |
| overview_batching.json[3] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| overview_batching.json[4] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| overview_batching.json[5] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| ws_354.jsonl (final state) | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 11 (5) | 1 / 9 / 20 |
| ws_1310.jsonl (final state) | 1 (1) | 1 | 1 | 41 | 22 | 135 (116) | 11 (5) | 1 / 9 / 20 |

### detail_1xn-014.json.gz

- Športy (natívny → scanner): `ufo:sprt:00` → soccer
- Kľúče trhov v arbitráži: `totals` 6, `away_totals` 5, `home_totals` 5, `1h_totals` 3, `ah` 3, `1h_h2h` 1, `btts` 1, `dc` 1, `dnb` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 1668, `engine_unsupported` 11
- So sémantikou, ale scanner ich neporovnáva: `čiara 2.0 nie je polová v povolenom rozsahu (push/refund)` 3, `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 2, `čiara -1.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 0.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 3.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 5.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 183 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:00-ev` 44× (Raskin, Nicolas - Hráč alebo jeho náhradník dá gól (90 min) – typ trhu nie je overený), `ufo:mtyp:00-he` 44× (Seys, Joaquin alebo jeho náhradník Supersub zaznamená asistenciu – typ trhu nie je overený), `ufo:mtyp:00-hf` 44× (Raskin, Nicolas strelí gól (prvý) – typ trhu nie je overený), `ufo:mtyp:00-hh` 44× (Aydin, Oguz strelí gól (prvý alebo posledný) – typ trhu nie je overený), `ufo:mtyp:00-hm` 44× (Vanaken, Hans strelí gól alebo asistuje – typ trhu nie je overený), `ufo:mtyp:00-la` 44× (Cuypers, Hugo zaznamená asistenciu – typ trhu nie je overený), `ufo:mtyp:00-ld` 44× (Seys, Joaquin - počet striel na bránku – typ trhu nie je overený), `ufo:mtyp:00-lf` 44× (Lukebakio, Dodi - počet striel – typ trhu nie je overený), `ufo:mtyp:00-lg` 44× (Kokcu, Orkun celkový počet faulov – typ trhu nie je overený), `ufo:mtyp:00-lj` 44× (Eskihellac, Mustafa (alebo jeho náhradník) počet faulov – typ trhu nie je overený), `ufo:mtyp:00-lk` 44× (Topcu, Emir Han dostane žltú kartu (Nepočíta sa - druhá ŽK pre hráča, po zápase a pre hráča na lavičke) – typ trhu nie je overený), `ufo:mtyp:00-ln` 44× (Sabbe, Kyriani počet gólov v zápase – typ trhu nie je overený)

### detail_1xn-022.json

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 8, `totals` 6, `dc` 1, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 146, `engine_unsupported` 3
- So sémantikou, ale scanner ich neporovnáva: `čiara 10.5 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 50 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-hk` 16× (Berkly Catton dá 2+ gólov – typ trhu nie je overený), `ufo:mtyp:zz-03` 12× (Carolina vyhrá, viac ako 6.5 gólov , Jackson Blake dá gól – typ trhu nie je overený), `ufo:mtyp:zz-04` 12× (Seattle vyhrá , Bobby McMann dá gól – typ trhu nie je overený), `ufo:mtyp:0w-hj` 10× (Bobby McMann zaznamená 2+ striel na bránku v zápase – typ trhu nie je overený), `ufo:mtyp:0w-04` 7× (Handicap v zápase 0.5 – handicap v zápase – bez prevádzkovej histórie, vyhodnotenie neoverené), `ufo:mtyp:0w-06` 5× (Seattle Kraken: počet gólov v zápase 3.5 – typ trhu nie je overený), `ufo:mtyp:0w-08` 5× (Carolina Hurricanes počet gólov v zápase 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0e` 5× (Handicap do rozhodnutia 3.5 – handicap do rozhodnutia – bez prevádzkovej histórie, vyhodnotenie neoverené), `ufo:mtyp:0w-0g` 5× (Seattle Kraken: počet gólov do rozhodnutia 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0h` 5× (Carolina Hurricanes: počet gólov do rozhodnutia 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-0l` 5× (Počet gólov v 1. tretine 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-0n` 4× (Carolina Hurricanes: počet gólov 1. tretine 1.5 – typ trhu nie je overený)

### detail_1xn-027.json

- Športy (natívny → scanner): `ufo:sprt:00` → soccer
- Kľúče trhov v arbitráži: `totals` 6, `away_totals` 5, `home_totals` 5, `1h_totals` 3, `ah` 3, `1h_h2h` 1, `btts` 1, `dc` 1, `dnb` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 176, `engine_unsupported` 11
- So sémantikou, ale scanner ich neporovnáva: `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 3, `čiara 2.0 nie je polová v povolenom rozsahu (push/refund)` 2, `čiara -1.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara -2.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 0.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 3.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 5.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 85 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:00-6z` 31× (Oba tímy dajú gól , Daniel Hakans dá gól – typ trhu nie je overený), `ufo:mtyp:00-76` 16× (Daniel Hakans bude vylúčený – typ trhu nie je overený), `ufo:mtyp:00-70` 12× (Fínsko vyhrá , Fredrik Jensen dá gól – typ trhu nie je overený), `ufo:mtyp:00-0i` 5× (Počet rohových kopov v zápase 6.5 – typ trhu nie je overený), `ufo:mtyp:00-3b` 5× (Počet gólov v 2. polčase 1.5 – typ trhu nie je overený), `ufo:mtyp:00-1l` 4× (Výsledok zápasu a počet gólov v zápase 3.5 – typ trhu nie je overený), `ufo:mtyp:00-23` 4× (Dvojtip/počet gólov 4.5 – typ trhu nie je overený), `ufo:mtyp:00-0t` 3× (1.polčas: počet rohových kopov 4.5 – typ trhu nie je overený), `ufo:mtyp:00-2h` 3× (1.polčas: handicap – typ trhu nie je overený), `ufo:mtyp:00-2j` 3× (1.poločas: Albánsko počet gólov 1.5 – typ trhu nie je overený), `ufo:mtyp:00-2k` 3× (1.polčas: Fínsko počet gólov 0.5 – typ trhu nie je overený), `ufo:mtyp:00-3c` 3× (2.polčas: Albánsko počet gólov 1.5 – typ trhu nie je overený)

### detail_live_1xn-28z.json

- Športy (natívny → scanner): `ufo:sprt:00` → soccer
- Kľúče trhov v arbitráži: `ah` 3, `home_totals` 3, `totals` 3, `away_totals` 2, `btts` 1, `dc` 1, `dnb` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `engine_unsupported` 8, `unclassified` 3
- So sémantikou, ale scanner ich neporovnáva: `čiara 2.0 nie je polová v povolenom rozsahu (push/refund)` 3, `čiara 1.0 nie je polová v povolenom rozsahu (push/refund)` 2, `čiara 0.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 3.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 4.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:00-19` 1× (zápas: súčet gólov – typ trhu nie je overený), `ufo:mtyp:00-2s` 1× (2. gól – typ trhu nie je overený), `ufo:mtyp:00-jo` 1× (Rozmedzie gólov – typ trhu nie je overený)

### detail_1xn-0bo.json[1371]

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 3, `totals` 3, `dc` 1, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 30, `engine_unsupported` 2
- So sémantikou, ale scanner ich neporovnáva: `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 17 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-04` 4× (Handicap v zápase -2 – handicap v zápase – bez prevádzkovej histórie, vyhodnotenie neoverené), `ufo:mtyp:0w-0c` 3× (Výsledok zápasu a počet gólov v zápase 5.5 – typ trhu nie je overený), `ufo:mtyp:0w-0l` 3× (Počet gólov v 2. tretine 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-06` 2× (Anyang Halla: počet gólov v zápase 3.5 – typ trhu nie je overený), `ufo:mtyp:0w-08` 2× (Yokohama Grits počet gólov v zápase 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0g` 2× (Anyang Halla: počet gólov do rozhodnutia 4.5 – typ trhu nie je overený), `ufo:mtyp:0w-0h` 2× (Yokohama Grits: počet gólov do rozhodnutia 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0m` 2× (Anyang Halla: počet gólov 2. tretine 0.5 – typ trhu nie je overený), `ufo:mtyp:0w-0n` 2× (Yokohama Grits: počet gólov 2. tretine 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-02` 1× (Výsledok zápasu bez remízy – stávka bez remízy – neoverené, či platí len riadny čas), `ufo:mtyp:0w-0j` 1× (Výsledok 2. tretiny – typ trhu nie je overený), `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený)

### detail_1xn-0bo.json[896]

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 3, `totals` 3, `dc` 1, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 30, `engine_unsupported` 2
- So sémantikou, ale scanner ich neporovnáva: `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 17 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-04` 4× (Handicap v zápase -2 – handicap v zápase – bez prevádzkovej histórie, vyhodnotenie neoverené), `ufo:mtyp:0w-0c` 3× (Výsledok zápasu a počet gólov v zápase 5.5 – typ trhu nie je overený), `ufo:mtyp:0w-0l` 3× (Počet gólov v 2. tretine 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-06` 2× (Anyang Halla: počet gólov v zápase 3.5 – typ trhu nie je overený), `ufo:mtyp:0w-08` 2× (Yokohama Grits počet gólov v zápase 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0g` 2× (Anyang Halla: počet gólov do rozhodnutia 4.5 – typ trhu nie je overený), `ufo:mtyp:0w-0h` 2× (Yokohama Grits: počet gólov do rozhodnutia 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0m` 2× (Anyang Halla: počet gólov 2. tretine 0.5 – typ trhu nie je overený), `ufo:mtyp:0w-0n` 2× (Yokohama Grits: počet gólov 2. tretine 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-02` 1× (Výsledok zápasu bez remízy – stávka bez remízy – neoverené, či platí len riadny čas), `ufo:mtyp:0w-0j` 1× (Výsledok 2. tretiny – typ trhu nie je overený), `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený)

### overview_prematch.json

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `dc` 59, `h2h_regtime` 59, `h2h` 56, `rt_totals` 2
- Vyradené zápasy: –
- Vyradené trhy: `engine_unsupported` 1
- So sémantikou, ale scanner ich neporovnáva: `čiara 10.5 nie je polová v povolenom rozsahu (push/refund)` 1
- Zápasy len s čiastočným zoznamom trhov: 59

### overview_live.json

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey, `ufo:sprt:35` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: `h2h` 2, `h2h_regtime` 2, `rt_totals` 2
- Vyradené zápasy: `fixture_suspended` 2, `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 5

### overview_batching.json[1]

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `dc` 1, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### overview_batching.json[2]

- Športy (natívny → scanner): `ufo:sprt:00` → soccer
- Kľúče trhov v arbitráži: `dc` 1, `dnb` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### overview_batching.json[3]

- Športy (natívny → scanner): `ufo:sprt:00` → soccer, `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `dc` 2, `h2h` 2, `dnb` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 2

### overview_batching.json[4]

- Športy (natívny → scanner): `ufo:sprt:00` → soccer, `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `dc` 2, `h2h` 2, `dnb` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 2

### overview_batching.json[5]

- Športy (natívny → scanner): `ufo:sprt:00` → soccer, `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `dc` 2, `h2h` 2, `dnb` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 2

### ws_354.jsonl (final state)

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 3, `totals` 3, `dc` 1, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 30, `engine_unsupported` 2
- So sémantikou, ale scanner ich neporovnáva: `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 17 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-04` 4× (Handicap v zápase -1 – handicap v zápase – bez prevádzkovej histórie, vyhodnotenie neoverené), `ufo:mtyp:0w-0c` 3× (Výsledok zápasu a počet gólov v zápase 7.5 – typ trhu nie je overený), `ufo:mtyp:0w-0l` 3× (Počet gólov v 2. tretine 2 – typ trhu nie je overený), `ufo:mtyp:0w-06` 2× (Anyang Halla: počet gólov v zápase 4.5 – typ trhu nie je overený), `ufo:mtyp:0w-08` 2× (Yokohama Grits počet gólov v zápase 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-0g` 2× (Anyang Halla: počet gólov do rozhodnutia 4.5 – typ trhu nie je overený), `ufo:mtyp:0w-0h` 2× (Yokohama Grits: počet gólov do rozhodnutia 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0m` 2× (Anyang Halla: počet gólov 2. tretine 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0n` 2× (Yokohama Grits: počet gólov 2. tretine 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-02` 1× (Výsledok zápasu bez remízy – stávka bez remízy – neoverené, či platí len riadny čas), `ufo:mtyp:0w-0j` 1× (Výsledok 2. tretiny – typ trhu nie je overený), `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený)

### ws_1310.jsonl (final state)

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 3, `totals` 3, `dc` 1, `h2h` 1, `h2h_regtime` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 30, `engine_unsupported` 2
- So sémantikou, ale scanner ich neporovnáva: `čiara 6.0 nie je polová v povolenom rozsahu (push/refund)` 1, `čiara 7.0 nie je polová v povolenom rozsahu (push/refund)` 1
- Trhy bez sémantiky: 17 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-04` 4× (Handicap v zápase -1 – handicap v zápase – bez prevádzkovej histórie, vyhodnotenie neoverené), `ufo:mtyp:0w-0c` 3× (Výsledok zápasu a počet gólov v zápase 7.5 – typ trhu nie je overený), `ufo:mtyp:0w-0l` 3× (Počet gólov v 2. tretine 2 – typ trhu nie je overený), `ufo:mtyp:0w-06` 2× (Anyang Halla: počet gólov v zápase 4.5 – typ trhu nie je overený), `ufo:mtyp:0w-08` 2× (Yokohama Grits počet gólov v zápase 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-0g` 2× (Anyang Halla: počet gólov do rozhodnutia 4.5 – typ trhu nie je overený), `ufo:mtyp:0w-0h` 2× (Yokohama Grits: počet gólov do rozhodnutia 2.5 – typ trhu nie je overený), `ufo:mtyp:0w-0m` 2× (Anyang Halla: počet gólov 2. tretine 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-0n` 2× (Yokohama Grits: počet gólov 2. tretine 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-02` 1× (Výsledok zápasu bez remízy – stávka bez remízy – neoverené, či platí len riadny čas), `ufo:mtyp:0w-0j` 1× (Výsledok 2. tretiny – typ trhu nie je overený), `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený)

## Dôkazy úplnosti

Enumerácia má dva kroky: štruktúra (športy → turnaje → zápasy) a trhy. Pre každý krok je dôkaz buď v kóde, alebo je NEOVERENÉ proti reálnej ponuke.

- **Deklarované počty stávkovky.** `PrematchEngine.status()` vracia `sports.listed/with_matches/non_match/filtered`, `tournaments.listed/fetched_ok/failed/pending/never_fetched/non_match/filtered/count_mismatches/sport_sums` a `fixtures.known/prematch/other_kind/never_fetched/fresh/overdue/started/removed/prematch_sports/prematch_tournaments` (`prematch.py` `status()`). Deklarovaný počet zápasov turnaja (`fixturesCount`) sa porovnáva s prijatými; rozdiel je v `count_mismatches` a v `reasons` (nikdy ticho). Rozdiel pri turnaji s `OUTRIGHTS` je podľa HAR outright položka – **hypotéza, NEOVERENÉ** (`surebet/fortuna/README.md`).
- **`Coverage` z adaptéra.** `adapter._prematch_coverage` skladá `declared` = {sports: `fixtures.prematch_sports`, competitions: `fixtures.prematch_tournaments`, fixtures: `fixtures.prematch`} – rôzne športy/turnaje známych PREMATCH zápasov, nie katalóg vrátane čisto LIVE ponuky, ktorú PREMATCH kanál nezbiera (reálny beh 17. 11. 2026: 188 zápasov `other_kind`). `pending` = {fixtures: nezačaté zápasy bez prvej snímky (`coverage.eligible − covered`), competitions: `tournaments.never_fetched`}, `complete` = `status['complete']`, `gaps` zo zapnutých filtrov. **Deklarované trhy sa neuvádzajú:** `totalMarketCount` Fortuny je príznak 0/1 (všetky záznamy vo `surebet/fortuna/fixtures`; reálny beh: deklarované „trhy“ 1 996 = počet zápasov), surová hodnota ostáva v `Fixture.extra["total_market_count"]`. Hub (`hub_source._declared`) počíta rovnako zo známych modelov kanála. Meranie pokrytia ide po kanáloch (`coverage.measure`), nie naraz za stávkovku.
- **Úplnosť prechodu je stav, nie sľub.** `coverage.measure` hlási problém, ak `Coverage.complete is not True`, ak je zozbierané < deklarované (`sports/competitions/fixtures`), ak niečo čaká, ak existujú `gaps`, ak zápas nemá celý zoznam trhov (`complete=False`), alebo ak je potvrdenie staršie než `max_age` (`coverage.py:38-91`). Obnova zoznamu, ktorá mešká menej než `STRUCTURE_GRACE` (2) × TTL, objavovanie neoznačí za neúplné; zlyhanie zoznamu áno. Store k tomu pridá `gaps`, `rejected_batches`, `rejected_fixtures`, `rejected_markets`, `confirmed_unknown`.
- **Koniec zoznamu a odstránenie.** Odstránenie zápasu/trhu je dovolené len po úspešnej autoritatívnej odpovedi; zlyhaná požiadavka dáta nemaže (`prematch.py:22-27`). Dokazujú `test_removal_only_after_successful_relist` (`fortuna/tests_prematch.py:682`) a `test_fixture_leaving_offer_is_removed_on_scanner_side` (`bookmakers/fortuna/tests_hub.py:215`).
- **Testy dokazujúce objavovanie a medzery.** `test_discovery_and_coverage` (`tests_prematch.py:258`), `test_failed_tournaments_incomplete` (`:307`), `test_other_sports_incomplete` (`:345`), `test_matches_refetch_on_count_change` (`:777`), `test_other_kinds_counted_not_scheduled` (`:421`), `test_config_filters` (`:799`); na strane adaptéra `test_prematch_coverage_gaps_list_every_restriction` (`bookmakers/fortuna/tests.py:723`) a na strane hubu `test_coverage_reports_pending_detail_and_navigation_queue` (`tests_hub.py:282`).
- **NEOVERENÉ:** neexistuje nezávislý menovateľ reálnej ponuky Fortuny (koľko športov/turnajov/zápasov naozaj existuje v danom okamihu). Preto `Coverage.declared` hovorí len to, čo o sebe tvrdí Fortuna, a `complete=True` dokazuje dokončený prechod tým, čo sa objaviť dalo. Celosvetová/aktuálna 100 % úplnosť sa netvrdí.

## Dostupné verzus zbierané

| Čo stávkovka ponúka | Adaptér | Prečo / dôkaz |
|---|---|---|
| 9 natívnych ID športov v `mapping.SPORTS` → 8 športov scannera | mapuje podľa ID, nie podľa `type` | Kriket má `type="baseball"`, eHokej `unknown`; virtuálne/e-varianty klasických športov v tabuľke zámerne nie sú, aby sa nespárovali s reálnymi zápasmi (`mapping.py:21-26`) |
| ďalšie športy mimo `SPORTS` | `sport_raw` zostane, `sport=None` → `sport_unmapped` | `ufo:sprt:35` je v `overview_live.json` a most ho vykáže ako `sport_unmapped` (evidence vyššie); ostatné neznáme športy sa v záznamoch nevyskytli |
| zápasy iného druhu než `MATCH` (LIVE, neznámy `kind`) | spočítajú sa (`fixtures.other_kind`), ale neplánujú sa na trhy a nie sú vo `views()` | `views()` vracia len `kind == "PREMATCH"` (`prematch.py:317-325`); dokazuje `test_other_kinds_counted_not_scheduled` (`tests_prematch.py:421`) |
| turnaje bez `MATCHES`/`fixturesCount == 0` | `non_match`, nefetchujú sa | `prematch.py:1165`, `:1206` |
| prehľadová odpoveď = len hlavné trhy (nie plný zoznam) | `Fixture.complete=False` (príznak `totalMarketCount` ostáva v `extra`) | evidence „Zápasy len s čiastočným zoznamom trhov“ (napr. 59 pri `overview_prematch`); v golden futbale prehľad neprinesie všetky trhy |
| trhy, ktorým scanner nerozumie | zbierajú sa, `semantics=None` + `note` | evidence „Trhy bez sémantiky“ pri každom zázname |
| filtre z `.env` | do `Coverage.gaps` ide dôvod | `FORTUNA_MODE=light`, `FORTUNA_MARKETS != detail`, `FORTUNA_SPORTS`, `FORTUNA_TOURNAMENTS`, nefunkčný detail, `FORTUNA_LIVE=0`, `FORTUNA_LIVE_SPORTS`, dosiahnutý `FORTUNA_LIVE_MAX_FIXTURES` (`adapter.py:214-246`, `:274-290`) |
| obmedzenie arbitráže (nie zberu) | `sport_filtered` / `sport_unmapped` v `Report` | `bridge.export` filtruje podľa `sports` (napr. `LIVE_SPORTS`); zber sa tým neobmedzuje (`bridge.py:200-210`) |

## PREMATCH a LIVE

- **PREMATCH – zbiera sa z oboch ciest.** Natívne z verejného offer API (`prematch.py`) a z browser hubu (`hub_source.py`). Zo záznamov je dokázané parsovanie detailu (166, 214, 1 706 trhov), prehľadu (59 zápasov) aj mapovanie na kontrakt; reálny natívny PREMATCH beh existuje len ako stav používateľovho behu zo 17. 11. 2026 pred opravou plánovača (nižšie), beh po oprave je **NEOVERENÉ**.
- **LIVE – natívne len s `FORTUNA_LIVE=1`.** Záznamy dokazujú prehratie WS session (`ws_354.jsonl`, `ws_1310.jsonl` – koncový stav 41 trhov / 22 typov) a parsovanie LIVE detailu (`detail_live_1xn-28z.json`, `detail_1xn-0bo.json`). **Reálny natívny LIVE beh 17. 11. 2026: 0 zozbieraných zápasov** – REST objavovanie našlo 178 LIVE zápasov, ale handshake WS z Pythonu dostal HTTP 403 (`terminal_reason ws_http_403`), runtime sa zastavil a zdroj je `blocked`. Natívna LIVE cesta preto v súčasnosti nefunguje; neobchádza sa.
- **LIVE – browser.** Reálny beh existuje len pre browser zber (`docs/fortuna-spustenie.md` §13, 15. 11. 2026): vek LIVE REST snímky 88 s pri cieli 90 s, per-fixture WS zmeny p50 11 s (nie latencia doručenia), 0× 403/429.
- **Prenos a zmeny.** `HubSource` exportuje VŠETKY trhy potvrdeného detailu (nie pomenovaný výber); nepotvrdený detail je `pending` v `Coverage`, zmazaný zápas je `removed`, LIVE zápas bez použiteľného LiveSync pohľadu sa vynechá s dôvodom v `Health`/`Coverage` – nič nezmizne ticho (`hub_source.py:1-16`). Čerstvosť sa nevyraďuje v hube, ale nesie ju `confirmed_at`/`max_age`, takže neaktuálne dáta odmietne most scannera (`hub_source.py:9-11`).

## Čerstvosť a obnova

**Pravidlá (kód):** PREMATCH `max_age` = `FORTUNA_MAX_AGE_FACTOR` (2) × interval kanála, ktorý trh priniesol (`adapter._max_age`, `adapter.py:192-195`); intervaly detailu `PrematchConfig.tiers` = ≤1 h 120 s, ≤6 h 300 s, ≤24 h 900 s, inak 3 600 s, prehľadu `overview_tiers` = 30/60/180/600 s (`prematch.py:82-86`). LIVE `max_age` = `FORTUNA_LIVE_STALE_SEC` (25 s); ticho na WS > 25 s = STALE; reconnect backoff 1→60 s, po výpadku nová kvalifikovaná snímka (`live.py:780-790`, `:1015-1075`). Hub `stale_after` = 25 s; browser PREMATCH tier brána `2 × tier` = 120/360/1 200/3 600 s (`hub.py:58`, `:296-300`, `docs/fortuna-spustenie.md` §14).

**Reálne merania (browser zber, 15. 11. 2026, `docs/fortuna-spustenie.md` §13):** beh 13:02–13:19 pri poslednom ingeste dal vek detailu <1 h max 68 s (cieľ 60), 1–6 h 191 s (180), 6–24 h 595 s (600), LIVE REST 88 s (90); žiadny budúci PREMATCH zápas nad exportnou bránou `2 × tier`; ~8,2 úspešných detailov/s, 0× 403/429, 0 HTTP chýb. Dokument výslovne uvádza, že **ide o veky jednej koncovej snímky, nie o namerané intervaly obnovy** – čísla sa preto nesmú čítať ako kadencia a neporovnávajú sa priamo s intervalovými mediánmi. Namerané intervaly obnovy pre natívny ani browser zber nie sú k dispozícii (**NEOVERENÉ**).

**Reálny natívny PREMATCH beh (17. 11. 2026, `ingest_status.json` ~17 min po štarte, pred opravou plánovača):** zozbierané 21 športov / 231 súťaží / 1 129 zápasov / 35 301 trhov / 79 031 výberov; známych PREMATCH zápasov 1 988, bez prvej snímky 868, čerstvých 784, po termíne 336 (max 720 s), expirovaných 304–335; vek potvrdenia medián 451 s, max 810 s. Plánovač: kapacita 2,0 req/s, dopyt 3,23 req/s, odhad plného prechodu detailov 994 s; v poslednej minúte 118 zo 119 požiadaviek boli zoznamy zápasov. Príčiny a opravy: `INTEGRATION.md`, „Diagnóza reálneho behu“. Čísla po oprave proti reálnej stránke **NEOVERENÉ**; simulácia plánovača je vo `VERIFICATION.md`.

**Obnova, medzery, duplicity – dôkaz podľa názvu testu:**

| Správanie | Test |
|---|---|
| stará odpoveď neprepíše novšiu množinu trhov | `test_out_of_order_guard` (`fortuna/tests_prematch.py:583`) |
| zlyhanie/timeout drží staré trhy a staré časy | `test_timeout_keeps_old_markets` (`:732`) |
| starší detail neprepíše novší prehľad | `test_stale_detail_does_not_override_newer_overview` (`:1019`) |
| boost skráti interval len v rámci hot okna | `test_hot_boost_shortens_interval` (`:992`) |
| 429 pauza a 403 stop HTTP klienta | `test_pause_429_and_403` (`:1043`) |
| mŕtve vlákno / blokovaný HTTP = nepoužiteľný zdroj | `test_prematch_unusable_when_thread_dies_or_http_is_blocked` (`bookmakers/fortuna/tests.py:750`) |
| LIVE heartbeat a strata session | `test_live_snapshot_heartbeat_and_session_loss` (`tests.py:802`), `test_live_coverage_gaps_and_unusable_states` (`:856`) |
| strata hubu = nepoužiteľný vzdialený zdroj | `test_hub_loss_makes_remote_source_unusable` (`tests_hub.py:177`) |
| reštart zberu = nová epocha bez duplicít | `test_collector_restart_resnapshots_without_duplicates` (`tests_hub.py:231`) |
| PREMATCH po `2 × tier` = `stale` | `test_prematch_stale_beyond_double_tier_is_reported` (`tests_hub.py:250`) |
| začatý PREMATCH sa odmietne s dôvodom | `test_started_prematch_is_rejected_with_reason` (`tests_hub.py:269`) |
| hub sa číta najviac raz za sekundu | `test_pump_reads_hub_at_most_once_per_second` (`tests_hub.py:312`) |
| objavovanie štruktúry má prednosť, obnova podľa TTL nevyhladuje trhy | `test_structure_refresh_does_not_starve_markets`, `test_ttl_refresh_waits_behind_due_markets_until_defer` (`fortuna/tests_prematch.py`) |
| meškanie obnovy zoznamu do 2 × TTL neznamená neúplné objavovanie, zlyhanie áno | `test_discovery_and_coverage`, `test_removal_only_after_successful_relist` (`fortuna/tests_prematch.py`) |
| LIVE 403 = `blocked` s dôvodom `ws_http_403` | `test_live_coverage_gaps_and_unusable_states` (`bookmakers/fortuna/tests.py`) |

## Sémantika trhov

Klasifikované trhy (s `Semantics`) a celkové trhy podľa evidence:

| Záznam | Trhy | Typy trhov | Trhy so sémantikou (typy) |
|---|---:|---:|---:|
| detail_1xn-014.json.gz | 1706 | 193 | 38 (10) |
| detail_1xn-022.json | 166 | 55 | 20 (5) |
| detail_1xn-027.json | 214 | 95 | 38 (10) |
| detail_live_1xn-28z.json | 26 | 11 | 23 (8) |
| detail_1xn-0bo.json[1371] | 41 | 22 | 11 (5) |
| detail_1xn-0bo.json[896] | 41 | 22 | 11 (5) |
| overview_prematch.json | 177 | 4 | 177 (4) |
| overview_live.json | 9 | 6 | 6 (3) |
| overview_batching.json[1] | 3 | 3 | 3 (3) |
| overview_batching.json[2] | 3 | 3 | 3 (3) |
| overview_batching.json[3] | 6 | 6 | 6 (6) |
| overview_batching.json[4] | 6 | 6 | 6 (6) |
| overview_batching.json[5] | 6 | 6 | 6 (6) |
| ws_354.jsonl (final state) | 41 | 22 | 11 (5) |
| ws_1310.jsonl (final state) | 41 | 22 | 11 (5) |

Klasifikované pravidlá (`mapping.TYPE_RULES`, `mapping.NAME_RULES`, `mapping.TYPE_NAME_RULES`) a ich kľúče sú v `INTEGRATION.md` (sekcia „Mapovanie na kontrakt“). Dôkazná úroveň sa líši:

- **Overené na záznamoch aj referenčnou vetvou:** hokej `0w-00`, `0w-0d`, `0w-01`, `0w-0f` (HAR live#896/live#1371/59 PRE-MATCH prehľadov); názvové pravidlá pre futbal `ufo:sprt:00`, tenis `0x`, stolný tenis `0j` a basketbal `0i` (overené 3. 11. 2026 na webe, nie v HAR).
- **Prenesené z produkcie, vyhodnotenie neoverené** (`evidence = "legacy: surebet/providers/fortuna.py:<riadok>, vyhodnotenie neoverené"`): hokej `0w-05` (góly v riadnom čase → `rt_totals`), futbal `00-2d`, `00-03`, `00-01`, `00-0u`, `00-2i`, `00-10`, `00-13`, `00-1c`, `00-0b` a volejbalové pravidlá podľa názvu typu (`TYPE_NAME_RULES`, žiadny volejbalový záznam). Na záznamoch dávajú tie isté ceny ako produkčný provider (test `test_equivalence_recorded_details` s dvoma orákulami), no pravidlá vyhodnotenia stávkovky (90 min, predĺženie, push) neboli doložené zo stránky Fortuny. Tvar je kontrolovaný prísne: tímové góly len pri zhode názvu typu s tímom zápasu, handicap len pri presnom mene tímu, zrkadlovej čiare a zhode čiary v názve trhu (`test_mapping_production_rules_fail_closed`).
- **Zámerne bez významu:** hokejové handicapy `0w-04`, `0w-0e` – produkčné pravidlo (`surebet/providers/fortuna.py:230`) na reálnych dátach nikdy nezabralo (NBSP v názvoch výsledkov), takže nemajú prevádzkovú históriu; `0w-02` bez remízy.

Neklasifikované trhy: v golden futbale 183 typov (najčastejšie hráčske trhy `ufo:mtyp:00-ev`, `00-he`, `00-hf` … po 44×), v hokeji 50 typov. Hokejové `0w-04`, `0w-0e`, `0w-02` majú dôvod priamo v `KNOWN_UNMAPPED`; zvyšok nesie `note="typ trhu nie je overený"`. Také trhy sa zbierajú a počítajú, ale neporovnávajú. Na ich overenie treba nový HAR z reálnej stránky (detail futbal, tenis, basketbal, st. tenis, volejbal, hádzaná; PRE-MATCH aj LIVE) a nové pravidlá + testy (probe R4, `surebet/fortuna/README.md`) – **NEOVERENÉ**.

## Neznáme, medzery a nepodporované

- **Plošná úplnosť reálnej ponuky NEOVERENÉ.** Deklarovaný rozsah stávkovky sa nedá porovnať so zozbieraným bez nezávislého menovateľa; `complete` dokazuje len dokončený prechod tým, čo sa objaviť dalo.
- **Záznamy pokrývajú tri športy** (futbal, hokej, jeden nezmapovaný `ufo:sprt:35`), hoci `SPORTS` mapuje osem. O pokrytí ostatných šiestich športov (tenis, basketbal, stolný tenis, volejbal, hádzaná, esports) nie je z reálnej stránky nič – **NEOVERENÉ**.
- **Natívny adaptér po portáži voči reálnej stránke NEOVERENÉ** – vrátane čerstvosti, súbežnosti REST (probe R9) a kapacity WS odberov (probe R10); spúšťa ich ručne človek (`surebet/fortuna/README.md`).
- **Maximálna veľkosť dávky prehľadu** – overené len 2 ID; pri vynechanom zápase sa dávka sama zmenší (`surebet/fortuna/README.md`).
- **Vyhodnotenie trhov prenesených z produkcie** (futbal mimo 1X2, hokej `0w-05`, volejbal) nie je doložené pravidlami Fortuny; hokejové handicapy sa neporovnávajú; význam rozdielu `fixturesCount` (outrighty?) zostáva hypotéza.
- **Vzdialený/browser režim nemá `refresh`/`boost`** – platí preň len `INGEST_MAX_SEND_AGE_SEC` (300 s).
- **Browser zber neprisľubuje pokrytie celej ponuky.** Katalóg je len to, čo karty navštívili; 5xx/403/429/Stop menia rozsah. Dashboard rozlišuje `discovery_coverage`, `overview_coverage`, `full_detail_coverage`, `fresh_detail_coverage` a lokálne percento nie je potvrdenie 100 % (`fortuna_validation/README.md`, `docs/fortuna-spustenie.md` §6).
- **Stav je len v pamäti** (adaptér aj hub); `ingest_status.json` je najviac 30 s starý a po smrti procesu zamrzne.

## Ako meranie zopakovať

```bash
# pokrytie záznamov (tabuľka + detaily na capture) – vložené do tejto stránky
./venv/bin/python -m surebet.ingestion evidence fortuna

# strojová podoba pre skripty
./venv/bin/python -m surebet.ingestion evidence fortuna --json

# registrácia adaptéra a stav bežiaceho zberu
./venv/bin/python -m surebet.ingestion list
./venv/bin/python -m surebet.ingestion status

# prečo trhy jedného zápasu (ne)idú do arbitráže (číta bežiaci export)
./venv/bin/python -m surebet.ingestion explain fortuna 'ufo:mtch:1xn-014'

# offline suity, ktoré dokazujú parsovanie, normalizáciu, medzery a obnovu
./venv/bin/python -m surebet.bookmakers.fortuna.tests
./venv/bin/python -m surebet.fortuna.tests_prematch
./venv/bin/python -m surebet.fortuna.tests_live
./venv/bin/python -m surebet.tests
```
