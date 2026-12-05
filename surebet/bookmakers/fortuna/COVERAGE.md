# Fortuna – pokrytie

Dlhšie produkčné meranie plánovača PREMATCH (3. 12. 2026): 34–36 športov, 408–410 súťaží, 2 248–2 254 objavených udalostí, 2 248–2 253 úplných detailov a 171 382–171 626 natívnych trhov. `discovery_complete=false`; detail známych udalostí nedokazuje úplnosť celej ponuky. Metóda, porovnanie s D a nezávislý historický katalóg: [`VERIFICATION.md`](VERIFICATION.md#produkcia-d-proti-3abdcd27fb4f).

Súbežný nezávislý prechod z rovnakého dňa: 41 športov, 421 súťaží, 207 kategórií.
Export mal 2 173 bežných PREMATCH zápasov, športové stránky 2 174, spoločných bolo
2 161 (globálne natívne ID). Športové stránky vynechali aj jeden stále dostupný
budúci zápas. [Audit ponuky a prenosu](VERIFICATION.md#prematch--súbežné-overenie-ponuky-a-prenosu-3-12-2026)
uvádza rozdiely, vetvy `RACES`/`OUTRIGHTS` a hranice dôkazu.

Historický natívny audit: 19. 11. 2026 (`VERIFICATION.md`); fixture tabuľky: `surebet/fortuna/fixtures` cez `python -m surebet.ingestion evidence fortuna`; historický browser beh: `docs/fortuna-spustenie.md` §13 (15. 11. 2026).

## Zhrnutie

Zaznamenané odpovede dokazujú, že adaptér vie rozparsovať a normalizovať tri športy (futbal `ufo:sprt:00`, hokej `ufo:sprt:0w` a jeden nezmapovaný `ufo:sprt:35`), že nič nezahadzuje ticho (každý trh má `semantics` alebo `note`) a že veľký detail (1 706 trhov / 2 796 výsledkov) prejde celý vrátane LIVE prehratia WS. Význam (Semantics) má užšia množina trhov: hokejové typy overené na HAR, futbalové typy prenesené z produkčného `surebet/providers/fortuna.py` (1X2, 1. polčas, dvojtip, bez remízy, góly, góly v 1. polčase, góly domácich/hostí, oba dajú gól, handicap), pravidlá podľa presného názvu, záznamami doložené typy (futbalové polčasy 2./tretinové trhy, tímové góly, európsky handicap; hokejové tretiny, tímové góly riadny čas/OT, hokejové handicapy) a volejbalové typovo-názvové pravidlá z produkcie; z 1 706 trhov golden futbalového detailu ide do arbitráže 67 trhov (140 kurzov), 67 trhov má význam. Fixture záznamy dokazujú parsovanie a normalizáciu, nie plošné pokrytie Fortuny. Autorizovaný natívny REST/WS beh z 18. 11. 2026 porovnal zber s objavenými oprávnenými PREMATCH zápasmi (2 125/2 125), nie s nezávislým menovateľom celého webu. PREMATCH aj LIVE a prenos do Odds Inspector sú reálne overené; zostávajúce medzery, čerstvosť a rozsah merania uvádza `VERIFICATION.md`.

## Overené športy, súťaže, zápasy a trhy

Výstup `./venv/bin/python -m surebet.ingestion evidence fortuna` (bez ručných úprav):
| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| detail_1xn-014.json.gz | 1 (0) | 1 | 1 | 1706 | 193 | 2796 (2791) | 96 (44) | 1 / 96 / 285 |
| detail_1xn-022.json | 1 (0) | 1 | 1 | 166 | 55 | 418 (418) | 80 (22) | 1 / 80 / 177 |
| detail_1xn-027.json | 1 (0) | 1 | 1 | 214 | 95 | 612 (607) | 86 (37) | 1 / 86 / 248 |
| detail_live_1xn-28z.json | 1 (1) | 1 | 1 | 26 | 11 | 57 (57) | 23 (8) | 1 / 23 / 48 |
| detail_1xn-0bo.json[1371] | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 38 (19) | 1 / 38 / 90 |
| detail_1xn-0bo.json[896] | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 38 (19) | 1 / 38 / 90 |
| overview_prematch.json | 59 (0) | 1 | 9 | 177 | 4 | 472 (466) | 177 (4) | 59 / 177 / 466 |
| overview_live.json | 5 (3) | 2 | 5 | 9 | 6 | 21 (21) | 6 (3) | 2 / 6 / 14 |
| overview_batching.json[1] | 1 (0) | 1 | 1 | 3 | 3 | 8 (8) | 3 (3) | 1 / 3 / 8 |
| overview_batching.json[2] | 1 (0) | 1 | 1 | 3 | 3 | 8 (8) | 3 (3) | 1 / 3 / 8 |
| overview_batching.json[3] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| overview_batching.json[4] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| overview_batching.json[5] | 2 (0) | 2 | 2 | 6 | 6 | 16 (16) | 6 (6) | 2 / 6 / 16 |
| ws_354.jsonl (final state) | 1 (1) | 1 | 1 | 41 | 22 | 135 (117) | 38 (19) | 1 / 38 / 90 |
| ws_1310.jsonl (final state) | 1 (1) | 1 | 1 | 41 | 22 | 135 (116) | 38 (19) | 1 / 38 / 89 |

### detail_1xn-014.json.gz

- Športy (natívny → scanner): `ufo:sprt:00` → soccer
- Kľúče trhov v arbitráži: `totals` 11, `ah` 7, `1h_totals` 5, `2h_totals` 5, `away_totals` 5, `home_totals` 5, `1h_ah` 3, `1h_eh` 3, `2h_ah` 3, `2h_eh` 3, `away_1h_totals` 3, `away_2h_totals` 3, `eh` 3, `home_1h_totals` 3, `home_2h_totals` 3, `x:h2h&totals` 3, `1h_btts` 1, `1h_dc` 1, `1h_dnb` 1, `1h_h2h` 1, `1h_range` 1, `2h_btts` 1, `2h_dc` 1, `2h_dnb` 1, `2h_h2h` 1, `2h_range` 1, `away_range` 1, `btts` 1, `dc` 1, `dnb` 1, `h2h` 1, `home_range` 1, `margin` 1, `range` 1, `x:1h_btts&2h_btts` 1, `x:1h_h2h&1h_btts` 1, `x:1h_h2h&h2h` 1, `x:1h_h2h&h2h&1h_totals` 1, `x:2h_h2h&2h_totals` 1, `x:h2h&btts` 1, `x:totals_2.5&btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 1610
- Trhy bez sémantiky: 149 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:00-ev` 44× (Raskin, Nicolas - Hráč alebo jeho náhradník dá gól (90 min) – typ trhu nie je overený), `ufo:mtyp:00-he` 44× (Seys, Joaquin alebo jeho náhradník Supersub zaznamená asistenciu – typ trhu nie je overený), `ufo:mtyp:00-hf` 44× (Raskin, Nicolas strelí gól (prvý) – typ trhu nie je overený), `ufo:mtyp:00-hh` 44× (Aydin, Oguz strelí gól (prvý alebo posledný) – typ trhu nie je overený), `ufo:mtyp:00-hm` 44× (Vanaken, Hans strelí gól alebo asistuje – typ trhu nie je overený), `ufo:mtyp:00-la` 44× (Cuypers, Hugo zaznamená asistenciu – typ trhu nie je overený), `ufo:mtyp:00-ld` 44× (Seys, Joaquin - počet striel na bránku – typ trhu nie je overený), `ufo:mtyp:00-lf` 44× (Lukebakio, Dodi - počet striel – typ trhu nie je overený), `ufo:mtyp:00-lg` 44× (Kokcu, Orkun celkový počet faulov – typ trhu nie je overený), `ufo:mtyp:00-lj` 44× (Eskihellac, Mustafa (alebo jeho náhradník) počet faulov – typ trhu nie je overený), `ufo:mtyp:00-lk` 44× (Topcu, Emir Han dostane žltú kartu (Nepočíta sa - druhá ŽK pre hráča, po zápase a pre hráča na lavičke) – typ trhu nie je overený), `ufo:mtyp:00-ln` 44× (Sabbe, Kyriani počet gólov v zápase – typ trhu nie je overený)

### detail_1xn-022.json

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 11, `rt_ah` 7, `totals` 6, `ah` 5, `away_rt_totals` 5, `away_totals` 5, `home_rt_totals` 5, `home_totals` 5, `away_p1_totals` 4, `home_p1_totals` 3, `p1_totals` 3, `dc` 1, `dnb` 1, `h2h` 1, `h2h_regtime` 1, `p1_btts` 1, `p1_dc` 1, `p1_dnb` 1, `p1_h2h` 1, `p2_btts` 1, `p2_dc` 1, `p2_dnb` 1, `p2_h2h` 1, `p2_totals` 1, `p3_btts` 1, `p3_dc` 1, `p3_dnb` 1, `p3_h2h` 1, `p3_totals` 1, `rt_btts` 1, `rt_margin` 1, `x:h2h_regtime&rt_totals` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 86
- Trhy bez sémantiky: 33 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-hk` 16× (Berkly Catton dá 2+ gólov – typ trhu nie je overený), `ufo:mtyp:zz-03` 12× (Carolina vyhrá, viac ako 6.5 gólov , Jackson Blake dá gól – typ trhu nie je overený), `ufo:mtyp:zz-04` 12× (Seattle vyhrá , Bobby McMann dá gól – typ trhu nie je overený), `ufo:mtyp:0w-hj` 10× (Bobby McMann zaznamená 2+ striel na bránku v zápase – typ trhu nie je overený), `ufo:mtyp:0w-0k` 3× (Ktorý tým dá 1. gól v 2. tretine – typ trhu nie je overený), `ufo:mtyp:0w-4r` 3× (Počet dvojminútových vylúčení v zápase 6.5 – typ trhu nie je overený), `ufo:mtyp:0w-4u` 3× (Počet striel na bránu v zápase 55.5 – typ trhu nie je overený), `ufo:mtyp:0w-4o` 2× (Počet gólov v presilovej hre v zápase 1.5 – typ trhu nie je overený), `ufo:mtyp:0w-07` 1× (Presný výsledok zápasu – typ trhu nie je overený), `ufo:mtyp:0w-0a` 1× (Súčet gólov v zápase – typ trhu nie je overený), `ufo:mtyp:0w-0u` 1× (Ktorý tím dá 1. gól v zápase – typ trhu nie je overený), `ufo:mtyp:0w-2y` 1× (Tretina s najvyšším počtom gólov – typ trhu nie je overený)

### detail_1xn-027.json

- Športy (natívny → scanner): `ufo:sprt:00` → soccer
- Kľúče trhov v arbitráži: `totals` 11, `ah` 7, `1h_totals` 5, `2h_totals` 5, `away_totals` 5, `home_totals` 5, `x:h2h&totals` 4, `1h_ah` 3, `1h_eh` 3, `away_1h_totals` 3, `away_2h_totals` 3, `eh` 3, `home_1h_totals` 3, `home_2h_totals` 3, `1h_btts` 1, `1h_dc` 1, `1h_dnb` 1, `1h_h2h` 1, `1h_range` 1, `2h_btts` 1, `2h_dc` 1, `2h_dnb` 1, `2h_h2h` 1, `2h_range` 1, `away_range` 1, `btts` 1, `dc` 1, `dnb` 1, `h2h` 1, `home_range` 1, `margin` 1, `range` 1, `x:1h_btts&2h_btts` 1, `x:1h_h2h&1h_btts` 1, `x:1h_h2h&h2h` 1, `x:h2h&btts` 1, `x:totals_2.5&btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 128
- Trhy bez sémantiky: 58 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:00-6z` 31× (Oba tímy dajú gól , Daniel Hakans dá gól – typ trhu nie je overený), `ufo:mtyp:00-76` 16× (Daniel Hakans bude vylúčený – typ trhu nie je overený), `ufo:mtyp:00-70` 12× (Fínsko vyhrá , Fredrik Jensen dá gól – typ trhu nie je overený), `ufo:mtyp:00-0i` 5× (Počet rohových kopov v zápase 6.5 – typ trhu nie je overený), `ufo:mtyp:00-23` 4× (Dvojtip/počet gólov 4.5 – typ trhu nie je overený), `ufo:mtyp:00-0t` 3× (1.polčas: počet rohových kopov 4.5 – typ trhu nie je overený), `ufo:mtyp:00-gr` 3× (Počet žltých kariet v zápase (Nepočíta sa - druhá ŽK pre hráča, po zápase, pre hráča na lavičke a realizačný tím) 4.5 – typ trhu nie je overený), `ufo:mtyp:00-gt` 2× (Fínsko Počet žltých kariet v zápase 1.5 – typ trhu nie je overený), `ufo:mtyp:00-gu` 2× (1.polčas: počet žltých kariet v zápase (Žlté karty pre trenérov a členov realizačného tímu sa nezapočítavajú.) 0.5 – typ trhu nie je overený), `ufo:mtyp:00-p1` 2× (Vyhrá zápas alebo povedie o 2 gól(y) – typ trhu nie je overený), `ufo:mtyp:00-04` 1× (Dvojitá šanca – typ trhu nie je overený), `ufo:mtyp:00-06` 1× (Červená karta (Nepočíta sa - ČK po zápase, pre hráčov na lavičke a realizačný tím) – typ trhu nie je overený)

### detail_live_1xn-28z.json

- Športy (natívny → scanner): `ufo:sprt:00` → soccer
- Kľúče trhov v arbitráži: `totals` 6, `ah` 5, `home_totals` 5, `away_totals` 3, `btts` 1, `dc` 1, `dnb` 1, `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 3
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:00-19` 1× (zápas: súčet gólov – typ trhu nie je overený), `ufo:mtyp:00-2s` 1× (2. gól – typ trhu nie je overený), `ufo:mtyp:00-jo` 1× (Rozmedzie gólov – typ trhu nie je overený)

### detail_1xn-0bo.json[1371]

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 5, `rt_ah` 4, `p2_totals` 3, `totals` 3, `x:h2h_regtime&rt_totals` 3, `away_p2_totals` 2, `away_rt_totals` 2, `away_totals` 2, `home_p2_totals` 2, `home_rt_totals` 2, `home_totals` 2, `dc` 1, `dnb` 1, `h2h` 1, `h2h_regtime` 1, `p2_ah` 1, `p2_btts` 1, `p2_dc` 1, `p2_h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 3
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený), `ufo:mtyp:0w-0u` 1× (Ktorý tím dá 4. gól v zápase – typ trhu nie je overený), `ufo:mtyp:0w-3m` 1× (Presný výsledok zápasu – typ trhu nie je overený)

### detail_1xn-0bo.json[896]

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 5, `rt_ah` 4, `p2_totals` 3, `totals` 3, `x:h2h_regtime&rt_totals` 3, `away_p2_totals` 2, `away_rt_totals` 2, `away_totals` 2, `home_p2_totals` 2, `home_rt_totals` 2, `home_totals` 2, `dc` 1, `dnb` 1, `h2h` 1, `h2h_regtime` 1, `p2_ah` 1, `p2_btts` 1, `p2_dc` 1, `p2_h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 3
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený), `ufo:mtyp:0w-0u` 1× (Ktorý tím dá 4. gól v zápase – typ trhu nie je overený), `ufo:mtyp:0w-3m` 1× (Presný výsledok zápasu – typ trhu nie je overený)

### overview_prematch.json

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `dc` 59, `h2h_regtime` 59, `h2h` 56, `rt_totals` 3
- Vyradené zápasy: –
- Vyradené trhy: –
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
- Kľúče trhov v arbitráži: `rt_totals` 5, `rt_ah` 4, `p2_totals` 3, `totals` 3, `x:h2h_regtime&rt_totals` 3, `away_p2_totals` 2, `away_rt_totals` 2, `away_totals` 2, `home_p2_totals` 2, `home_rt_totals` 2, `home_totals` 2, `dc` 1, `dnb` 1, `h2h` 1, `h2h_regtime` 1, `p2_ah` 1, `p2_btts` 1, `p2_dc` 1, `p2_h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 3
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený), `ufo:mtyp:0w-0u` 1× (Ktorý tím dá 4. gól v zápase – typ trhu nie je overený), `ufo:mtyp:0w-3m` 1× (Presný výsledok zápasu – typ trhu nie je overený)

### ws_1310.jsonl (final state)

- Športy (natívny → scanner): `ufo:sprt:0w` → icehockey
- Kľúče trhov v arbitráži: `rt_totals` 5, `rt_ah` 4, `p2_totals` 3, `totals` 3, `x:h2h_regtime&rt_totals` 3, `away_p2_totals` 2, `away_rt_totals` 2, `away_totals` 2, `home_p2_totals` 2, `home_rt_totals` 2, `home_totals` 2, `dc` 1, `dnb` 1, `h2h` 1, `h2h_regtime` 1, `p2_ah` 1, `p2_btts` 1, `p2_dc` 1, `p2_h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 3
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `ufo:mtyp:0w-0k` 1× (Ktorý tým dá 2. gól v 2. tretine – typ trhu nie je overený), `ufo:mtyp:0w-0u` 1× (Ktorý tím dá 4. gól v zápase – typ trhu nie je overený), `ufo:mtyp:0w-3m` 1× (Presný výsledok zápasu – typ trhu nie je overený)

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

**Pravidlá (kód):** PREMATCH `max_age` = `FORTUNA_MAX_AGE_FACTOR` (2) × interval kanála, ktorý trh priniesol (`adapter._max_age`). Detail má pásma `PrematchConfig.tiers` ≤1 h 180 s, ≤6 h 400 s, ≤24 h 900 s, inak 1 800 s. Pre TTL sa použije aktuálne pásmo × mierka uložená pri potvrdení detailu (najmenej 1) v `FixtureView.detail_scale`; neskorší boost, nové zápasy ani výpadok ho nepredĺžia. Pred prvým detailom je mierka 1. Nominálny `schedule.fit_scale` (0,5×–4×) závisí od rozpočtu pruhu `FORTUNA_MIN_INTERVAL` a latencie úspešných čítaní, nie od spomalenia po 429/503 či timeoutov.

Prehľad použije `overview_tiers` 30/60/180/600 s v bočnom kanáli, inak pásmo hlavného. Rola platí pre konkrétny trh od požiadavky, ktorá ho naposledy potvrdila (`Market.overview_request`). Ani koniec cooldownu 404, ani nový prehľad iných trhov jeho platnosť nezmenia. Overenie: `test_overview_cooldown_expiry_reprobes_detail_after_earlier_detail`, `test_overview_role_from_request_time`, `test_fallback_does_not_revive_untouched_side_market`.

LIVE `max_age` = `FORTUNA_LIVE_STALE_SEC` (25 s); ticho na WS > 25 s = STALE, reconnect backoff 1→60 s, po výpadku nová kvalifikovaná snímka. Hub `stale_after` = 25 s; browser PREMATCH tier brána `2 × tier` = 120/360/1 200/3 600 s (`docs/fortuna-spustenie.md` §14).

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
| detail_1xn-014.json.gz | 1706 | 193 | 96 (44) |
| detail_1xn-022.json | 166 | 55 | 80 (22) |
| detail_1xn-027.json | 214 | 95 | 86 (37) |
| detail_live_1xn-28z.json | 26 | 11 | 23 (8) |
| detail_1xn-0bo.json[1371] | 41 | 22 | 38 (19) |
| detail_1xn-0bo.json[896] | 41 | 22 | 38 (19) |
| overview_prematch.json | 177 | 4 | 177 (4) |
| overview_live.json | 9 | 6 | 6 (3) |
| overview_batching.json[1] | 3 | 3 | 3 (3) |
| overview_batching.json[2] | 3 | 3 | 3 (3) |
| overview_batching.json[3] | 6 | 6 | 6 (6) |
| overview_batching.json[4] | 6 | 6 | 6 (6) |
| overview_batching.json[5] | 6 | 6 | 6 (6) |
| ws_354.jsonl (final state) | 41 | 22 | 38 (19) |
| ws_1310.jsonl (final state) | 41 | 22 | 38 (19) |

Klasifikované pravidlá (`mapping.TYPE_RULES`, `mapping.NAME_RULES`, `mapping.TYPE_NAME_RULES`) a ich kľúče sú v `INTEGRATION.md` (sekcia „Mapovanie na kontrakt“). Dôkazná úroveň sa líši:

- **Overené na záznamoch aj referenčnou vetvou:** hokej `0w-00`, `0w-0d`, `0w-01`, `0w-0f` (HAR live#896/live#1371/59 PRE-MATCH prehľadov); názvové pravidlá pre futbal `ufo:sprt:00`, tenis `0x`, stolný tenis `0j` a basketbal `0i` (overené 3. 11. 2026 na webe, nie v HAR).
- **Doložené záznamami 23. 11. 2026** (detail_1xn-014/027/022/0bo; názov typu + `syntheticGroupKey` alebo tvar výsledkov overený proti starým cestám): futbal `00-2w` (2. polčas 1X2), `00-3b` (góly v 2. polčase), `00-2h`/`00-37` (polčasové handicapy), `00-61` (európsky handicap – orientácia: „0:1“ má cenu „2“ rovnakú ako dvojtip X2 v riadnom čase; 1xn-014 obe 1,32, 1xn-027 obe 1,72), `00-2j`/`00-2k`/`00-3c`/`00-3d` (tímové góly polčasov), `00-2n`/`00-3g` (polčasové BTTS); hokej `0w-0j` (tretinové 1X2), `0w-0o` (tretinové BTTS), `0w-0l` (góly v tretine), `0w-0m`/`0w-0n` (tímové góly v tretine), `0w-0r` (handicap v tretine), `0w-06`/`0w-08` (tímové góly zápasu, riadny čas) a `0w-0g`/`0w-0h` (tímové góly do rozhodnutia = vrátane predĺženia/nájazdov; ceny na rovnakých čiarach sa líšia od riadneho času), `0w-04` (handicap v zápase = riadny čas, group bez prípony incl.) a `0w-0e` (handicap do rozhodnutia = vrátane predĺženia; ceny na rovnakých čiarach rovnaké ako 0w-04, rozsah rozhoduje skupina).
- **Prenesené z produkcie, vyhodnotenie neoverené** (`evidence = "legacy: surebet/providers/fortuna.py:<riadok>, vyhodnotenie neoverené"`): hokej `0w-05` (góly v riadnom čase → `rt_totals`), futbal `00-2d`, `00-03`, `00-01`, `00-0u`, `00-2i`, `00-10`, `00-13`, `00-1c`, `00-0b` a volejbalové pravidlá podľa názvu typu (`TYPE_NAME_RULES`, žiadny volejbalový záznam). Na záznamoch dávajú tie isté ceny ako produkčný provider (test `test_equivalence_recorded_details` s dvoma orákulami), no pravidlá vyhodnotenia stávkovky (90 min, predĺženie, push) neboli doložené zo stránky Fortuny. Tvar je kontrolovaný prísne: tímové góly len pri zhode názvu typu s tímom zápasu, handicap len pri presnom mene tímu, zrkadlovej čiare a zhode čiary v názve trhu (`test_mapping_production_rules_fail_closed`).
- **Doložené záznamami a herným plánom 24. 11. 2026** (kombinované trhy): futbal `00-1l` (výsledok×počet gólov), `00-20` (2. polčas výsledok×góly), `00-1j` (zápas×BTTS), `00-2q` (1. polčas×BTTS), `00-1k` (BTTS×góly), `00-26` (BTTS 1. polčasu×BTTS 2. polčasu), `00-1n` (1. polčas×zápas), `00-2v` (1. polčas×zápas×góly 1. polčasu 0,5); hokej `0w-0c` (výsledok×počet gólov). Časti v riadnom čase (§ 15.2/§ 14.11); dôkaz tvaru výsledkov + cenová konzistencia marginalizovaných kurzov proti samostatným trhom toho istého zápasu (0,0033–0,0244; detaily v `mapping.py` pri `_COMBO_W` a evidence jednotlivých pravidiel). DC kombinácie (`00-23`, `00-22`, `00-21`, `00-1y`, `00-1w`), multiskóre `00-28`, correct scores a trhy „prvý gól“ zostávajú neklasifikované (význam nie je doložený).
- **Doložené záznamami a herným plánom 24. 11. 2026** (intervaly, dvojtip/bez remízy úsekov): futbal `00-24`/`00-29`/`00-2a` (multigóly), `00-25`/`00-27`/`00-16`/`00-17` (tímové multigóly a presné góly, názov typu = tím zápasu), `00-3e` (presne gólov v 2. polčase), `00-09` (víťazný náskok), `00-2f`/`00-2y`/`00-2g`/`00-2z` (polčasový dvojtip/bez remízy); hokej `0w-02` (bez remízy, riadny čas), `0w-03` (víťazný náskok, riadny čas), `0w-0t`/`0w-0q` (tretinový dvojtip/bez remízy). Rozsah: herný plán Fortuna § 15.2 a § 14.11 (oficiálny výsledok = základný hrací čas).
- **Doložené záznamami 26. 11. 2026** (hokej): `0w-0b` „Každý z tímov dá gól v zápase“ = oba tímy dajú gól v **riadnom čase**. Dôkaz: `syntheticGroupKey = both_teams_to_score` **bez** prípony `(incl._ot_and_decisive_so)`, ktorú nesú všetky trhy vrátane predĺženia (`0w-0d`/`0e`/`0f`/`0g`/`0h`), výsledky presne `Áno`/`Nie` (`detail_1xn-022`, trh `ufo:mkt:1xn-022-034`: Áno 1,08 / Nie 7,00) a § 14.11 herného plánu Fortuna („v zápase“ = len základný hrací čas). Engine ho preto počíta ako `rt_btts` (riadny čas), kým trh vrátane predĺženia by mal kľúč bez `rt_` – zámena rozsahu nemôže splynúť (`test_mapping_hockey_match_btts`).
- **Oprava chyby 26. 11. 2026** (hokej `0w-0r`): „Handicap v <n>. tretine“ sa klasifikoval ako handicap **celého zápasu** v riadnom čase, lebo pravidlo `SIDE_HANDICAP` čítalo čiaru z výsledkov, ale `syntheticGroupKey` (`<n>th_period_-_handicap`) ignorovalo. Kurz tretiny sa tak mohol porovnať s handicapom zápasu (falošný surebet) a pri zhode čiary s trhom `0w-04` by most vyradil oba trhy ako `duplicate_key` (`detail_1xn-0bo`: `p2_ah_+1.5` namiesto `rt_ah_+1.5`; test `test_mapping_hockey_period_handicap`, kľúč tretiny = `p<k>_ah_<line>` podľa `INTEGRATION.md`).

Neklasifikované trhy: v golden futbale 149 typov (najčastejšie hráčske trhy `ufo:mtyp:00-ev`, `00-he`, `00-hf` ... po 44×), v hokeji 33 typov. `KNOWN_UNMAPPED` je prázdny; zvyšok nesie `note="typ trhu nie je overený"`. Také trhy sa zbierajú a počítajú, ale neporovnávajú.

**Prečo 139 964 zozbieraných a 25 671 oprávnených trhov (reálny beh 19. 11. 2026).** Na zachyteniach je pomer rovnaký: 644 z 2 486 trhov (25,9 %) má význam, 1 842 nie. Dôvody podľa druhu trhu (nie podľa športu), spočítané z `recorded()` 26. 11. 2026 – kategóriu určuje pole trhu, preto sa trhy neprekrývajú (rovnaké typové ID sa môže objaviť v dvoch kategóriách, keď má parameter):

| Dôvod neklasifikovania | Trhy | Podiel | Príklady natívnych typov |
|---|---:|---:|---|
| hráčske/parametrické trhy (`specifiers = {teamId}`, variant `GOALSCORER`): strely, góly, asistencie, fauly, karty, ofsajdy hráča | 1 358 | 73,7 % | `00-ev`, `00-he`, `00-hf`, `00-ld`, `0w-hk`, `0w-hj` |
| kompozitná ponuka bet-builder (`variant = COMPOUND_EXT`) | 193 | 10,5 % | `00-6z`, `00-70`, `00-71`, `00-76`, `zz-03`, `zz-04` |
| tímové trhy s parametrom `teamId` (rohy, strely, karty, fauly jedného tímu) | 44 | 2,4 % | `00-0j`, `00-ks`, `00-l5`, `00-gt` |
| počty, ktoré scanner nemá ako jednotku: rohy 40, karty 21, strely 17, fauly 4, ofsajdy 4, penalty/presilovka/ostatné počty 42 | 128 | 7,0 % | `00-0i`, `00-0t`, `00-0h`, `00-gr`, `00-hb`, `00-h7`, `00-hv`, `00-h3`, `0w-4r` |
| kompozity „tím vyhrá / do čistého konta / oba polčasy / alebo nad 2,5 gólu“ | 36 | 2,0 % | `00-1r`, `00-1h`, `00-7b`, `00-33`, `0w-57` |
| prvý/posledný gól, „ktorý tím dá gól“, gól v nadstavenom čase, čas 1. gólu | 30 | 1,6 % | `00-2s`, `00-3a`, `00-1e`, `0w-0u`, `00-q0`, `00-7a` |
| correct score a multiskóre | 13 | 0,7 % | `00-6w`, `00-3j`, `00-28`, `0w-07` |
| DC kombinácie – engine pozná kombinácie len z 1X2 / počtu gólov / BTTS | 13 | 0,7 % | `00-22`, `00-23`, `00-21`, `00-1y`, `00-1w` |
| odd/even (súčet gólov) 6, polčas/tretina s najviac gólmi 3, goal range s neznámou príponou `(ap)` 1 | 10 | 0,5 % | `00-19`, `0w-0a`, `00-1t`, `00-jo` |
| kompozity „remíza alebo nad/pod 2,5 gólu“ | 6 | 0,3 % | `00-6i`, `00-6j`, `00-7b`, `00-7c`, `00-7d`, `00-7e` |
| hráčsky variant bez parametra | 6 | 0,3 % | `00-6x`, `00-6y`, `00-73` |
| eHokej `ufo:sprt:35` (nezmapovaný šport; 3 trhy v `overview_live`) | 3 | 0,2 % | `35-08`, `35-01`, `35-04` |
| neznámy tvar `00-04` (názov „Dvojitá šanca“, `group = half_time_or_full_time`, výsledky 1/0/2 so súčtom implied 1,50) | 2 | 0,1 % | `00-04` |

Väčšinu teda netvorí chyba mapovania: 84 % neklasifikovaných trhov sú hráčske a kompozitné trhy, pre ktoré scanner nemá rodinu (hráčske trhy sú navyše jednostranné – žiadna noha neplatí, keď hráč nič nezaznamená; viď `docs/arbitrage-market-coverage.md`, „Known limits“). Druhý najväčší zdroj je chýbajúca jednotka pre rohy/karty/strely/fauly/ofsajdy a rodiny correct score / odd-even / prvý gól / HT-FT / DC kombinácie. Na ich overenie treba nový HAR z reálnej stránky (detail futbal, tenis, basketbal, st. tenis, volejbal, hádzaná; PRE-MATCH aj LIVE), nové pravidlá + testy (probe R4, `surebet/fortuna/README.md`) a pre nové jednotky aj zmenu engine – **NEOVERENÉ**.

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
- **Hokejové „oba tímy dajú gól“ (`0w-0b`)** je klasifikované a dosiahne arbitráž, ale žiadny iný adaptér v repozitári ten istý trh neponúka a v `surebet/settlement_profiles.py` pre Fortuna/icehockey/btts profil nie je – prípadná zhoda by mala `basis="unknown"`. Profil treba doplniť až s druhým zdrojom (mimo tohto balíka).
- **Tenis, basketbal, stolný tenis, volejbal a hádzaná** majú v záznamoch len názvové pravidlá (0x/0i/0j) alebo žiadne (`0y` hádzaná): ich typové ID, sady výsledkov ani rozsah nie sú doložené, preto sa neklasifikujú. Chýbajúci záznam nie je dôkaz neexistencie trhu.
- **Vzdialený/browser režim nemá `refresh`** – platí preň len `INGEST_MAX_SEND_AGE_SEC` (300 s). `boost` sa natívnemu producentovi (`python -m surebet.ingestion serve`) posiela cez `POST /odds/v1/boost`; browser hub a receivery ho nepodporujú (404, bez vplyvu).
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

## Wave 1 – offline rozšírenie klasifikácie (`feat/fortuna-v2-acquisition`)

Tabuľka 15 zaznamenaných futbalových/hokejových fixtures vyššie ostáva 100 % zachovaná (`surebet.ingestion evidence fortuna`). Nasledujúce pokrytie bolo overené offline prehratím produkčnej snímky `export_before.json` (1 717 zápasov, 33 športov, 293 súťaží, 95 359 natívnych trhov / 246 498 výberov; bez nových požiadaviek na Fortunu):

| Šport | Zápasy | Natívne trhy | Klasifikované trhy (pred → po) | Klasifikované výbery (pred → po) | Výpočtom oprávnené trhy (po) |
|---|---:|---:|---:|---:|---:|
| Futbal (`00`) | 815 | 80 930 | 31 356 → 31 356 | 95 226 → 95 226 | 31 356 |
| Hokej (`0w`) | 96 | 5 437 | 4 068 → 4 068 | 9 186 → 9 186 | 4 068 |
| Basketbal (`0i`) | 89 | 3 639 | 135 → **1 673** | 335 → **3 814** | 1 673 |
| Tenis (`0x`) | 210 | 3 049 | 200 → **1 839** | 400 → **3 678** | 1 839 |
| Hádzaná (`0y`) | 51 | 402 | 0 → **348** | 0 → **1 006** | 348 |
| Volejbal (`0m`) | 21 | 155 | 73 → **98** | 146 → **196** | 98 |
| Stolný tenis (`0j`) | 103 | 103 | 103 → 103 | 206 → 206 | 103 |
| E-športy (`02`/`03`/`08`/`23`) | 23 | 198 | 0 → **22** | 0 → **44** | 22 |
| **Spolu (všetkých 33 športov)** | **1 717** | **95 359** | **35 935 (37,68 %) → 39 515 (41,44 %)** | **105 499 (42,80 %) → 113 372 (45,99 %)** | **39 507** |

- Klasifikácia ≠ overená cross-bookmaker settlement kompatibilita: nové rozsahy basketbalu, hádzanej, tenisu, volejbalu a e-športov ostávajú `settlement.UNVERIFIED`.
- Neznáme trhy sú zachované v natívnej ponuke a zoskupené cez `adapter.review_evidence(limit=200)` (200 skupín; top 5 tvoria futbalové hráčske/kombo trhy `00-lq`, `00-6z`, `00-ln`, `00-ev`, `00-hh`).
- Prehľadové typy zúžené dynamicky cez `useful_overview_types`: futbal 217 → 41, basketbal 64 → 21, hokej 61 → 23, hádzaná 23 → 16, tenis 23 → 11, volejbal 23 → 10.
