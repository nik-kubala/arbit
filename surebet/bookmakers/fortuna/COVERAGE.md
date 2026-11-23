# Fortuna – pokrytie

Posledné natívne meranie: 19. 11. 2026 (`VERIFICATION.md`); fixture tabuľky: `surebet/fortuna/fixtures` cez `python -m surebet.ingestion evidence fortuna`; historický browser beh: `docs/fortuna-spustenie.md` §13 (15. 11. 2026).

## Zhrnutie

Zaznamenané odpovede dokazujú, že adaptér vie rozparsovať a normalizovať tri športy (futbal `ufo:sprt:00`, hokej `ufo:sprt:0w` a jeden nezmapovaný `ufo:sprt:35`), že nič nezahadzuje ticho (každý trh má `semantics` alebo `note`) a že veľký detail (1 706 trhov / 2 796 výsledkov) prejde celý vrátane LIVE prehratia WS. Význam (Semantics) má užšia množina trhov: hokejové typy overené na HAR, futbalové typy prenesené z produkčného `surebet/providers/fortuna.py` (1X2, 1. polčas, dvojtip, bez remízy, góly, góly v 1. polčase, góly domácich/hostí, oba dajú gól, handicap), pravidlá podľa presného názvu, záznamami doložené typy (futbalové polčasy 2./tretinové trhy, tímové góly, európsky handicap; hokejové tretiny, tímové góly riadny čas/OT, hokejové handicapy) a volejbalové typovo-názvové pravidlá z produkcie; z 1 706 trhov golden futbalového detailu ide do arbitráže 67 trhov (140 kurzov), 67 trhov má význam. Fixture záznamy dokazujú parsovanie a normalizáciu, nie plošné pokrytie Fortuny. Autorizovaný natívny REST/WS beh z 18. 11. 2026 porovnal zber s objavenými oprávnenými PREMATCH zápasmi (2 125/2 125), nie s nezávislým menovateľom celého webu. PREMATCH aj LIVE a prenos do Odds Inspector sú reálne overené; zostávajúce medzery, čerstvosť a rozsah merania uvádza `VERIFICATION.md`.

## Overené športy, súťaže, zápasy a trhy

Výstup `./venv/bin/python -m surebet.ingestion evidence fortuna` (bez ručných úprav):

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| detail_1xn-014.json.gz | 1 (0) | 1 | 1 | 1706 | 193 | 2796 (2791) | 73 (23) | 1 / 73 / 158 |
| detail_1xn-022.json | 1 (0) | 1 | 1 | 166 | 55 | 418 (418) | 70 (16) | 1 / 70 / 145 |
| detail_1xn-027.json | 1 (0) | 1 | 1 | 214 | 95 | 612 (607) | 67 (21) | 1 / 67 / 141 |
| detail_live_1xn-28z.json | 1 (1) | 1 | 1 | 26 | 11 | 57 (57) | 23 (8) | 1 / 23 / 48 |
| detail_1xn-0bo.json[1371] | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 33 (16) | 1 / 33 / 69 |
| detail_1xn-0bo.json[896] | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 33 (16) | 1 / 33 / 69 |
| overview_prematch.json | 59 (0) | 1 | 9 | 177 | 4 | 472 (466) | 177 (4) | 59 / 177 / 466 |
| overview_live.json | 5 (3) | 2 | 5 | 9 | 6 | 21 (21) | 6 (3) | 2 / 6 / 14 |
| overview_batching.json[1] | 1 (0) | 1 | 1 | 3 | 3 | 8 (8) | 3 (3) | 1 / 3 / 8 |
| overview_batching.json[2] | 1 (0) | 1 | 1 | 3 | 3 | 8 (8) | 3 (3) | 1 / 3 / 8 |
| overview_batching.json[3] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| overview_batching.json[4] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| overview_batching.json[5] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| ws_354.jsonl (final state) | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 33 (16) | 1 / 33 / 69 |
| ws_1310.jsonl (final state) | 1 (1) | 1 | 1 | 41 | 22 | 135 (116) | 33 (16) | 1 / 33 / 69 |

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

Enumerácia má dva kroky: štruktúra (športy → súťaže → udalosti) a detaily trhov. Pokrytie jedného kroku nedokazuje pokrytie druhého.

- **Deklarované počty stávkovky.** `PrematchEngine.status()` rozlišuje vetvy `MATCHES`, `OUTRIGHTS` a `RACES`. Pri zmiešanom turnaji sa `fixturesCount` porovnáva so zjednotením ID z `/matches` a `/outrights`; nesúlad je v `count_mismatches` a `reasons`. Dostihy majú zoznam po športe; stav vetvy sa hlási oddelene od turnajov.
- **`Coverage` z adaptéra.** `adapter._prematch_coverage` skladá `declared` = {sports: `fixtures.prematch_sports`, competitions: `fixtures.prematch_tournaments`, fixtures: `fixtures.prematch`} – rôzne športy/turnaje známych PREMATCH zápasov, nie katalóg vrátane čisto LIVE ponuky, ktorú PREMATCH kanál nezbiera (reálny beh 17. 11. 2026: 188 zápasov `other_kind`). `pending` = {fixtures: nezačaté zápasy bez prvej snímky (`coverage.eligible − covered`), competitions: `tournaments.never_fetched`}, `complete` = `status['complete']`, `gaps` zo zapnutých filtrov. **Deklarované trhy sa neuvádzajú:** `totalMarketCount` Fortuny je príznak 0/1 (všetky záznamy vo `surebet/fortuna/fixtures`; reálny beh: deklarované „trhy“ 1 996 = počet zápasov), surová hodnota ostáva v `Fixture.extra["total_market_count"]`. Hub (`hub_source._declared`) počíta rovnako zo známych modelov kanála. Meranie pokrytia ide po kanáloch (`coverage.measure`), nie naraz za stávkovku.
- **Úplnosť prechodu je stav, nie sľub.** `coverage.measure` hlási problém, ak `Coverage.complete is not True`, ak je zozbierané < deklarované (`sports/competitions/fixtures`), ak niečo čaká, ak existujú `gaps`, ak zápas nemá celý zoznam trhov (`complete=False`), alebo ak je potvrdenie staršie než `max_age` (`coverage.py:38-91`). Obnova zoznamu, ktorá mešká menej než `STRUCTURE_GRACE` (2) × TTL, objavovanie neoznačí za neúplné; zlyhanie zoznamu áno. Store k tomu pridá `gaps`, `rejected_batches`, `rejected_fixtures`, `rejected_markets`, `confirmed_unknown`.
- **Koniec zoznamu a odstránenie.** Odstránenie zápasu/trhu je dovolené len po úspešnej autoritatívnej odpovedi; zlyhaná požiadavka dáta nemaže (`prematch.py:22-27`). Dokazujú `test_removal_only_after_successful_relist` (`fortuna/tests_prematch.py:682`) a `test_fixture_leaving_offer_is_removed_on_scanner_side` (`bookmakers/fortuna/tests_hub.py:215`).
- **Offline dôkaz objavovania a medzier.** `test_non_match_catalogue_uses_independent_authoritative_lists` overuje zmiešaný turnaj, outright-only a dostihy až po export otvorených a pozastavených výberov. `test_discovery_and_coverage` na staršom zázname vie o chýbajúcich outrightoch a zámerne nehlási úplnosť. Ostatné scenáre pokrývajú nedostupný zoznam, neznámy druh, obnovu po zmene počtu a konfiguračný filter.
- **Nezávislé REST prechody 19. 11.** V hodinovom teste 2 477/2 494 referenčných PREMATCH ID v exporte, vrátane 85/85 outrightov a 75/75 dostihov. LIVE collector objavil 101/101 a 104/104 ID pred a po odpojení, v exporte bolo 91 a 90 z týchto množín. Katalógy sa čítali v rôznych časoch. Kontrola hĺbky porovnala vzorky, nepreukázala úplnosť všetkých detailov (`VERIFICATION.md`).

## Dostupné verzus zbierané

| Čo stávkovka ponúka | Adaptér | Prečo / dôkaz |
|---|---|---|
| 9 natívnych ID športov v `mapping.SPORTS` → 8 športov scannera | mapuje podľa ID, nie podľa `type` | Kriket má `type="baseball"`, eHokej `unknown`; virtuálne/e-varianty klasických športov v tabuľke zámerne nie sú, aby sa nespárovali s reálnymi zápasmi (`mapping.py:21-26`) |
| ďalšie športy mimo `SPORTS` | `sport_raw` zostane, `sport=None` → `sport_unmapped` | `ufo:sprt:35` je v `overview_live.json` a most ho vykáže ako `sport_unmapped` (evidence vyššie); ostatné neznáme športy sa v záznamoch nevyskytli |
| iný časový režim (`LIVE`, neznámy `kind`) v PREMATCH katalógu | spočíta sa (`fixtures.other_kind`), ale neplánuje sa na trhy a nie je vo `views()` | `views()` vracia len `kind == "PREMATCH"`; dokazuje `test_other_kinds_counted_not_scheduled` |
| PREMATCH `OUTRIGHTS` a `RACES` | samostatné zoznamy, rovnaký natívny detail, bez `Semantics` | v druhom nezávislom prechode 85/85 outrightov, 75/75 dostihov; zhodné ID trhov a výberov v 12 non-MATCHES kontrolných detailoch (`VERIFICATION.md`, 19. 11. 2026) |
| prehľadová odpoveď = len hlavné trhy (nie plný zoznam) | `Fixture.complete=False` (príznak `totalMarketCount` ostáva v `extra`) | evidence „Zápasy len s čiastočným zoznamom trhov“ (napr. 59 pri `overview_prematch`); v golden futbale prehľad neprinesie všetky trhy |
| trhy, ktorým scanner nerozumie | zbierajú sa, `semantics=None` + `note` | evidence „Trhy bez sémantiky“ pri každom zázname |
| filtre z `.env` | do `Coverage.gaps` ide dôvod | `FORTUNA_MODE=light`, `FORTUNA_MARKETS != detail`, `FORTUNA_SPORTS`, `FORTUNA_TOURNAMENTS`, nefunkčný detail, `FORTUNA_LIVE=0`, `FORTUNA_LIVE_SPORTS`, dosiahnutý `FORTUNA_LIVE_MAX_FIXTURES` (`adapter.py:214-246`, `:274-290`) |
| obmedzenie arbitráže (nie zberu) | `sport_filtered` / `sport_unmapped` v `Report` | `bridge.export` filtruje podľa `sports` (napr. `LIVE_SPORTS`); zber sa tým neobmedzuje (`bridge.py:200-210`) |

## PREMATCH a LIVE

- **PREMATCH – natívna aj browser cesta.** Verejné offer API (`prematch.py`) aj browser hub (`hub_source.py`) zostávajú dostupné. Historický natívny CLI pri 4 req/s dokončil prvý prechod 2 125/2 125 objavených oprávnených zápasov za 807,5 s; Inspector mal 128 462 trhov, 290 257 výberov a 0 čakajúcich či expirovaných. Tento beh bol pred rozšírením o outrighty a dostihy (`VERIFICATION.md`, 18. 11. 2026).
- **LIVE – natívne s `FORTUNA_LIVE=1`.** Po zmene handshake na variant bez Origin s pravdivým UA prešli STOMP, odbery, REST detaily aj skutočné zmeny cien bez prehliadača. V autorizovanom 19,5-minútovom behu koncový Inspector prijímal použiteľný LIVE zdroj so 120 zo 127 známych zápasov, 2 167 trhmi a 5 909 výbermi; nejednoznačné/nepotvrdené dáta zostali vyradené. Historický beh 17. 11. skončil terminálnym `ws_http_403`; jeho presná príčina sa neizolovala a ďalšie odmietnutie sa stále neobchádza (`VERIFICATION.md`).
- **LIVE – browser alternatíva.** Historický beh z `docs/fortuna-spustenie.md` §13 (15. 11. 2026): vek LIVE REST snímky 88 s pri cieli 90 s, vek poslednej per-fixture WS zmeny p50 11 s (nie latencia doručenia), 0× 403/429. Browser nie je podmienkou overeného natívneho CLI.
- **Natívny audit po oprave plánovača 19. 11.** Koncový Inspector: PREMATCH 2 494 udalostí, 195 130 trhov a 437 447 výberov; LIVE 128 udalostí, 3 311 trhov a 9 430 výberov. LIVE objavil 136/136 pred odpojením a 133/133 po obnove; pri porovnaní exportoval 123 a 118 z týchto množín. Špička 148 odberov bez lokálneho pretečenia, nie dôkaz kapacity 500. Presné medzery a časovanie v `VERIFICATION.md`.
- **Hodinový natívny test 19. 11.** Koncový Inspector: PREMATCH 2 510 udalostí, 196 418 trhov a 440 588 výberov; LIVE 73 udalostí, 1 452 trhov a 4 119 výberov. Dva nové cykly detailu boli pozorované u 891 z 2 446 priebežne oprávnených PREMATCH ID, nie v celej ponuke. LIVE špička 117 odberov bez lokálneho pretečenia, 30 katalógových prechodov a úspešný reconnect. Celodenná záťaž a kapacita 500 odberov neboli preukázané.
- **Prenos a zmeny.** `HubSource` exportuje VŠETKY trhy potvrdeného detailu (nie pomenovaný výber); nepotvrdený detail je `pending` v `Coverage`, zmazaný zápas je `removed`, LIVE zápas bez použiteľného LiveSync pohľadu sa vynechá s dôvodom v `Health`/`Coverage` – nič nezmizne ticho (`hub_source.py:1-16`). Čerstvosť sa nevyraďuje v hube, ale nesie ju `confirmed_at`/`max_age`, takže neaktuálne dáta odmietne most scannera (`hub_source.py:9-11`).

## Čerstvosť a obnova

**Pravidlá (kód):** PREMATCH `max_age` = `FORTUNA_MAX_AGE_FACTOR` (2) × interval kanála, ktorý trh priniesol (`adapter._max_age`, `adapter.py:192-195`); intervaly detailu `PrematchConfig.tiers` = ≤1 h 120 s, ≤6 h 300 s, ≤24 h 900 s, inak 3 600 s, prehľadu `overview_tiers` = 30/60/180/600 s (`prematch.py:82-86`). LIVE `max_age` = `FORTUNA_LIVE_STALE_SEC` (25 s); ticho na WS > 25 s = STALE; reconnect backoff 1→60 s, po výpadku nová kvalifikovaná snímka (`live.py:780-790`, `:1015-1075`). Hub `stale_after` = 25 s; browser PREMATCH tier brána `2 × tier` = 120/360/1 200/3 600 s (`hub.py:58`, `:296-300`, `docs/fortuna-spustenie.md` §14).

**Reálne merania podľa pásma.** Hodinový natívny test pozoroval aspoň dve nové snímky pre všetky priebežne oprávnené ID, ktoré zostali v pásmach 120/300/900 s (9/173/653 ID). Mediány medzier boli 120,9/301,4/902,1 s; 1 553 ID zostalo v pásme 3 600 s a po začiatku sledovania skupiny nedostalo žiadnu ďalšiu snímku. Historický browser beh z 15. 11. poskytol len jednorazové veky: <1 h max 68 s, 1–6 h 191 s, 6–24 h 595 s, LIVE REST 88 s; ~8,2 úspešných detailov/s, bez HTTP chýb (`docs/fortuna-spustenie.md` §13). Vek potvrdenia nie je latencia zmeny ceny.

**Historický natívny PREMATCH beh (17. 11. 2026, `ingest_status.json` ~17 min po štarte, pred opravou plánovača):** zozbierané 21 športov / 231 súťaží / 1 129 zápasov / 35 301 trhov; známych PREMATCH zápasov 1 988, bez prvej snímky 868, čerstvých 784, po termíne 336 (max 720 s), expirovaných 304–335; vek potvrdenia medián 451 s, max 810 s. Plánovač: kapacita 2,0 req/s, dopyt 3,23 req/s, odhad plného prechodu detailov 994 s; v poslednej minúte 118 zo 119 požiadaviek boli zoznamy zápasov. Príčiny a opravy: `INTEGRATION.md`, „Diagnóza reálneho behu“. V historickom 19,5-minútovom behu po R9 bol PREMATCH vek potvrdenia medián 606,6 s / max 902,8 s, LIVE 1,2 s, na oboch zdrojoch na konci expirované trhy 0 (`VERIFICATION.md`). Vek PREMATCH je zmes pásiem a úvodného prechodu; LIVE potvrdenie socketu nie je nezávisle zmeraná latencia ceny.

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
| detail_1xn-014.json.gz | 1706 | 193 | 73 (23) |
| detail_1xn-022.json | 166 | 55 | 70 (16) |
| detail_1xn-027.json | 214 | 95 | 67 (21) |
| detail_live_1xn-28z.json | 26 | 11 | 23 (8) |
| detail_1xn-0bo.json[1371] | 41 | 22 | 33 (16) |
| detail_1xn-0bo.json[896] | 41 | 22 | 33 (16) |
| overview_prematch.json | 177 | 4 | 177 (4) |
| overview_live.json | 9 | 6 | 6 (3) |
| overview_batching.json[1] | 3 | 3 | 3 (3) |
| overview_batching.json[2] | 3 | 3 | 3 (3) |
| overview_batching.json[3] | 6 | 6 | 6 (6) |
| overview_batching.json[4] | 6 | 6 | 6 (6) |
| overview_batching.json[5] | 6 | 6 | 6 (6) |
| ws_354.jsonl (final state) | 41 | 22 | 33 (16) |
| ws_1310.jsonl (final state) | 41 | 22 | 33 (16) |

Klasifikované pravidlá (`mapping.TYPE_RULES`, `mapping.NAME_RULES`, `mapping.TYPE_NAME_RULES`) a ich kľúče sú v `INTEGRATION.md` (sekcia „Mapovanie na kontrakt“). Dôkazná úroveň sa líši:

- **Overené na záznamoch aj referenčnou vetvou:** hokej `0w-00`, `0w-0d`, `0w-01`, `0w-0f` (HAR live#896/live#1371/59 PRE-MATCH prehľadov); názvové pravidlá pre futbal `ufo:sprt:00`, tenis `0x`, stolný tenis `0j` a basketbal `0i` (overené 3. 11. 2026 na webe, nie v HAR).
- **Doložené záznamami 23. 11. 2026** (detail_1xn-014/027/022/0bo; názov typu + `syntheticGroupKey` alebo tvar výsledkov overený proti starým cestám): futbal `00-2w` (2. polčas 1X2), `00-3b` (góly v 2. polčase), `00-2h`/`00-37` (polčasové handicapy), `00-61` (európsky handicap – orientácia: „0:1“ má cenu „2“ rovnakú ako dvojtip X2 v riadnom čase; 1xn-014 obe 1,32, 1xn-027 obe 1,72), `00-2j`/`00-2k`/`00-3c`/`00-3d` (tímové góly polčasov), `00-2n`/`00-3g` (polčasové BTTS); hokej `0w-0j` (tretinové 1X2), `0w-0o` (tretinové BTTS), `0w-0l` (góly v tretine), `0w-0m`/`0w-0n` (tímové góly v tretine), `0w-0r` (handicap v tretine), `0w-06`/`0w-08` (tímové góly zápasu, riadny čas) a `0w-0g`/`0w-0h` (tímové góly do rozhodnutia = vrátane predĺženia/nájazdov; ceny na rovnakých čiarach sa líšia od riadneho času), `0w-04` (handicap v zápase = riadny čas, group bez prípony incl.) a `0w-0e` (handicap do rozhodnutia = vrátane predĺženia; ceny na rovnakých čiarach rovnaké ako 0w-04, rozsah rozhoduje skupina).
- **Prenesené z produkcie, vyhodnotenie neoverené** (`evidence = "legacy: surebet/providers/fortuna.py:<riadok>, vyhodnotenie neoverené"`): hokej `0w-05` (góly v riadnom čase → `rt_totals`), futbal `00-2d`, `00-03`, `00-01`, `00-0u`, `00-2i`, `00-10`, `00-13`, `00-1c`, `00-0b` a volejbalové pravidlá podľa názvu typu (`TYPE_NAME_RULES`, žiadny volejbalový záznam). Na záznamoch dávajú tie isté ceny ako produkčný provider (test `test_equivalence_recorded_details` s dvoma orákulami), no pravidlá vyhodnotenia stávkovky (90 min, predĺženie, push) neboli doložené zo stránky Fortuny. Tvar je kontrolovaný prísne: tímové góly len pri zhode názvu typu s tímom zápasu, handicap len pri presnom mene tímu, zrkadlovej čiare a zhode čiary v názve trhu (`test_mapping_production_rules_fail_closed`).
- **Zámerne bez významu:** hokej `0w-02` stávka bez remízy – neoverené, či platí len riadny čas (engine hokejové DNB neporovnáva, preto otvoriť otázku dôkazu).

Neklasifikované trhy: v golden futbale 172 typov (najčastejšie hráčske trhy `ufo:mtyp:00-ev`, `00-he`, `00-hf` ... po 44×), v hokeji 41 typov. Známe prípady s dôvodom v `KNOWN_UNMAPPED` (len `0w-02`); zvyšok nesie `note="typ trhu nie je overený"`. Také trhy sa zbierajú a počítajú, ale neporovnávajú. Na ich overenie treba nový HAR z reálnej stránky (detail futbal, tenis, basketbal, st. tenis, volejbal, hádzaná; PRE-MATCH aj LIVE) a nové pravidlá + testy (probe R4, `surebet/fortuna/README.md`) – **NEOVERENÉ**.

### Profily vyhodnotenia stávok (D5 fáza 2, `surebet/settlement_profiles.py`)

| Šport | Rodina | Doložené faktory | Dôkaz |
|---|---|---|---|
| futbal | h2h | postponement: neznáme, regulation_vs_overtime: **regulation** | `INTEGRATION.md:112` (0w-00 „riadny čas, 1/0/2“; HAR) |
| futbal | dc | regulation_vs_overtime: **regulation**, postponement: neznáme | `INTEGRATION.md:114,123` (0w-01 dvojtip riadny čas; HAR) |
| futbal | dnb | regulation_vs_overtime: **regulation**, postponement: neznáme | `INTEGRATION.md:121` (00-03; prenesené z produkcie, vyhodnotenie neoverené) |
| futbal | totals | regulation_vs_overtime: neznáme (00-0u z produkcie), postponement: neznáme | `INTEGRATION.md:122` |
| futbal | btts | postponement: neznáme | `INTEGRATION.md:125` (00-1c z produkcie, vyhodnotenie neoverené) |
| hokej | h2h | regulation_vs_overtime: neznáme (rodina mieša 0w-00 riadny čas a 0w-0d vrátane predĺženia) | `INTEGRATION.md:112-113` |
| hokej | crossot | regulation_vs_overtime: **overtime**, postponement: neznáme | `INTEGRATION.md:113` (0w-0d „vrátane predĺženia a rozhodujúceho nájazdu“; HAR) |
| tenis | h2h | retirement: neznáme, player_not_starting: neznáme, min_duration: neznáme | `INTEGRATION.md:133-137` (0x/0j „Víťaz zápasu“ winner/2/match/na; overené 3. 11. 2026 na webe) |

Riadny čas futbalu/hokeja a hokej vrátane predĺženia sú doložené z HAR; životné udalosti
(odstúpenie, skreč, odloženie) zostávajú neznáme, takže všetky páry sú `unverified`.
Detaily a postup schvaľovania: `docs/settlement-profiles.md`.

## Neznáme, medzery a nepodporované

- **Plošná úplnosť reálnej ponuky NEOVERENÁ.** Rozdiely nezávislého REST porovnania podľa ID a monitoringu trhov/výberov sú v `VERIFICATION.md`; nejde o dôkaz celodennej úplnosti ani neznámych rozhraní.
- **Katalógový a cenový menovateľ sú rôzne.** Audit 20. 11. našiel v aktívnom exporte
  2 613/2 626 surových PREMATCH a 81/87 LIVE katalógových ID; pri následnej kontrole
  otvorených cien 80/84 PREMATCH (4 už LIVE) v stratifikovanej vzorke a 76/76 LIVE
  zo všetkých referenčných ID. Prázdne detaily nemenia pôvodný počet. Pozri
  [operatívny audit](VERIFICATION.md#autorizovaný-audit-pokrytia-a-obnovy-20-11-2026).
- **Sanitizované fixture záznamy pokrývajú tri športy** (futbal, hokej, jeden nezmapovaný `ufo:sprt:35`), hoci `SPORTS` mapuje osem. Koncový audit 19. 11. zozbieral 35 PREMATCH a 13 LIVE športov. Prevádzkové počty nenahrádzajú záznamy na offline regresiu ani dôkaz vyhodnotenia.
- **LIVE udržateľnosť zostáva otvorená.** Krátky beh pozoroval najviac 142 trhových odberov, jeden reálny reconnect a 10 prechodov katalógu. Celodenná stabilita, limit 500 WS odberov, najväčšie detaily pri záťaži a prístup z inej IP neboli overené. Ďalšie reálne meranie vyžaduje osobitné povolenie.
- **Maximálna veľkosť dávky prehľadu** – overené len 2 ID; pri vynechanom zápase sa dávka sama zmenší (`surebet/fortuna/README.md`).
- **Vyhodnotenie trhov prenesených z produkcie** (futbal mimo 1X2, hokej `0w-05`, volejbal) nie je doložené pravidlami Fortuny. Hokejové handicapy, outrighty a dostihy sa neporovnávajú.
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
