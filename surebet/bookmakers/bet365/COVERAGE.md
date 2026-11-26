# Bet365 – pokrytie

Posledné meranie: 2026-11-17 · zdroj: štyri sanitizované záznamy vo `fixtures/`.

## Zhrnutie

Implementácia zachováva ponuky z dodaných pohľadov, nie celý web Bet365. Katalóg hokeja deklaruje 33 položiek vrátane Virtual Ice Hockey; úplný priechod všetkými ich detailmi nie je doložený. Čísla nižšie sú z izolovaného mapovania HTTP odpovedí a prehratia každého fyzického WS spojenia, nie zo živého behu. Duplicitné pohľady a opakované spojenia sa nesmú sčítať na počet unikátnych zápasov webu.

Stĺpec „Do arbitráže“ je štrukturálny výsledok nástroja `evidence`, ktorý záznamom vytvorí synteticky použiteľný zdroj. **Neoprávňuje používať HTTP ceny:** skutočný collector dáva HTTP vetve vždy `Health.usable=False`. Samotné PM snímky nemajú význam ani identitu účastníkov; za behu sa spájajú s HTTP metadátami rovnakej karty a generácie, nikdy s ich cenami. Tento spojený tok overuje `tests_hub.py`, arbitráž overuje `tests.py` a localhost smoke v `VERIFICATION.md`.

## Overené športy, súťaže, zápasy a trhy

Nasleduje neupravený výstup `python -m surebet.ingestion evidence bet365`:

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| live:ws:socket-9:OVInPlay_26_0 | 141 (141) | 14 | 65 | 178 | 25 | 542 (383) | 0 (0) | 0 / 0 / 0 |
| live:ws:socket-9:6V204628515C1A_26_0 | 1 (1) | 1 | 1 | 190 | 98 | 479 (433) | 0 (0) | 0 / 0 / 0 |
| hockey-live:http:2:getsplashpods | 12 (0) | 1 | 2 | 36 | 3 | 72 (72) | 0 (0) | 0 / 0 / 0 |
| hockey-live:ws:socket-7:InPlay_26_0 | 117 (117) | 8 | 47 | 117 | 9 | 255 (228) | 0 (0) | 0 / 0 / 0 |
| prematch:http:2:coupon | 1 (0) | 1 | 1 | 305 | 40 | 889 (882) | 1 (1) | 1 / 1 / 3 |
| prematch:http:6:partial | 1 (0) | 1 | 1 | 2 | 1 | 10 (10) | 0 (0) | 0 / 0 / 0 |
| prematch:http:7:partial | 1 (0) | 1 | 1 | 2 | 1 | 10 (10) | 0 (0) | 0 / 0 / 0 |
| prematch:http:8:partial | 1 (0) | 1 | 1 | 3 | 1 | 12 (12) | 0 (0) | 0 / 0 / 0 |
| prematch:http:9:partial | 1 (0) | 1 | 1 | 3 | 1 | 3 (3) | 0 (0) | 0 / 0 / 0 |
| prematch:http:20:partial | 1 (0) | 1 | 1 | 1 | 1 | 10 (10) | 0 (0) | 0 / 0 / 0 |
| prematch:http:21:partial | 1 (0) | 1 | 1 | 1 | 1 | 10 (10) | 0 (0) | 0 / 0 / 0 |
| prematch:http:22:partial | 1 (0) | 1 | 1 | 1 | 1 | 9 (9) | 0 (0) | 0 / 0 / 0 |
| prematch:http:23:partial | 1 (0) | 1 | 1 | 6 | 1 | 179 (175) | 0 (0) | 0 / 0 / 0 |
| prematch:http:24:partial | 1 (0) | 1 | 1 | 6 | 1 | 192 (189) | 0 (0) | 0 / 0 / 0 |
| prematch:http:25:partial | 1 (0) | 1 | 1 | 3 | 3 | 156 (156) | 0 (0) | 0 / 0 / 0 |
| prematch:http:26:partial | 1 (0) | 1 | 1 | 1 | 1 | 3 (3) | 0 (0) | 0 / 0 / 0 |
| prematch:http:27:partial | 1 (0) | 1 | 1 | 3 | 3 | 144 (143) | 0 (0) | 0 / 0 / 0 |
| prematch:http:28:partial | 1 (0) | 1 | 1 | 5 | 1 | 119 (115) | 0 (0) | 0 / 0 / 0 |
| prematch:http:29:partial | 1 (0) | 1 | 1 | 1 | 1 | 3 (3) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-7:PM202407734-148397567 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-7:PM202407734-148397563 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-7:PM202407734-148397566 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-109:PM202407734-148397566 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-109:PM202407734-148397563 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-109:PM202407734-148397567 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-221:PM202407734-148397566 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-221:PM202407734-148397563 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-221:PM202407734-148397567 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-302:PM202407734-148397563 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-302:PM202407734-148397566 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| prematch:ws:socket-302:PM202407734-148397567 | 1 (1) | 1 | 1 | 1 | 1 | 1 (1) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:2:getsplashpods | 12 (0) | 1 | 2 | 36 | 3 | 72 (72) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:4:upcomingmatches | 69 (0) | 1 | 22 | 201 | 3 | 402 (398) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:10:upcomingmatches | 12 (0) | 1 | 1 | 145 | 1 | 1278 (1243) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:13:upcomingmatches | 25 (0) | 1 | 25 | 150 | 1 | 675 (450) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:16:upcomingmatches | 55 (0) | 1 | 18 | 165 | 3 | 330 (330) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:18:getsplashpods | 11 (0) | 1 | 1 | 33 | 3 | 66 (66) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:23:markets | 11 (0) | 1 | 1 | 33 | 3 | 66 (66) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:27:markets | 5 (0) | 1 | 1 | 15 | 3 | 30 (30) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:29:markets | 6 (0) | 1 | 1 | 18 | 3 | 36 (36) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:32:markets | 7 (0) | 1 | 1 | 21 | 3 | 42 (42) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:http:35:outrights | 1 (0) | 1 | 1 | 1 | 1 | 374 (374) | 0 (0) | 0 / 0 / 0 |
| hockey-catalogue:ws:socket-8:InPlay_26_0 | 128 (128) | 7 | 51 | 128 | 9 | 287 (261) | 0 (0) | 0 / 0 / 0 |

### live:ws:socket-9:OVInPlay_26_0

- Športy (natívny → scanner): `1` → soccer, `13` → tennis, `14` → NEZMAPOVANÝ, `15` → NEZMAPOVANÝ, `151` → esports, `17` → icehockey, `18` → basketball, `2` → NEZMAPOVANÝ, `3` → NEZMAPOVANÝ, `4` → NEZMAPOVANÝ, `88` → NEZMAPOVANÝ, `91` → volleyball, `92` → tabletennis, `94` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 120, `sport_unmapped` 21
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 141

### live:ws:socket-9:6V204628515C1A_26_0

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_start` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### hockey-live:http:2:getsplashpods

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 12
- Vyradené trhy: `unclassified` 36
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 12× (Celkovo – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 12× (Hendikep – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 12× (Stávka Na Víťazstvo – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 12

### hockey-live:ws:socket-7:InPlay_26_0

- Športy (natívny → scanner): `1` → soccer, `13` → tennis, `151` → esports, `17` → icehockey, `18` → basketball, `91` → volleyball, `92` → tabletennis, `94` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 116, `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 117

### prematch:http:2:coupon

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: `h2h` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 304
- Trhy bez sémantiky: 40 typov; najčastejšie (typ, počet, príklad – dôvod): `177817` 34× (Team Goals Range – Yes | rozsah gólov tímu – vyhodnotenie neoverené), `177816` 32× (Match Goals Range – Yes | rozsah gólov zápasu – vyhodnotenie neoverené), `177819` 32× (1st Half Goals Range – Yes | rozsah gólov 1. polčasu – vyhodnotenie neoverené), `177820` 32× (2nd Half Goals Range – Yes | rozsah gólov 2. polčasu – vyhodnotenie neoverené), `177818` 30× (Team Goals Range – Yes | typ trhu nie je overený), `177821` 30× (Results/Goals Range – Yes | výsledok/rozsah gólov – vyhodnotenie neoverené), `177822` 30× (Double Chance/Goals Range – Yes | dvojitá šanca/rozsah gólov – vyhodnotenie neoverené), `177717` 9× (BetBoost – kombinovaná ponuka alebo jej zložka; samostatné vyhodnotenie nie je doložené), `50921` 9× (Shots – 1+ | typ trhu nie je overený), `50538` 8× (BetBoost – kombinovaná ponuka alebo jej zložka; samostatné vyhodnotenie nie je doložené), `177719` 6× (BetBoost – kombinovaná ponuka alebo jej zložka; samostatné vyhodnotenie nie je doložené), `64` 5× (Score or Assist – Score | typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:6:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:7:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:8:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:9:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:20:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:21:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:22:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:23:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:24:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:25:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:26:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:27:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:28:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:http:29:partial

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-7:PM202407734-148397567

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-7:PM202407734-148397563

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-7:PM202407734-148397566

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-109:PM202407734-148397566

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-109:PM202407734-148397563

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-109:PM202407734-148397567

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-221:PM202407734-148397566

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-221:PM202407734-148397563

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-221:PM202407734-148397567

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-302:PM202407734-148397563

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-302:PM202407734-148397566

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### prematch:ws:socket-302:PM202407734-148397567

- Športy (natívny → scanner): `` → NEZMAPOVANÝ
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### hockey-catalogue:http:2:getsplashpods

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 12
- Vyradené trhy: `unclassified` 36
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 12× (Celkovo – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 12× (Hendikep – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 12× (Stávka Na Víťazstvo – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 12

### hockey-catalogue:http:4:upcomingmatches

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 65, `started` 3, `no_participants` 1
- Vyradené trhy: `unclassified` 189
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 65× (NHL – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 65× (NHL – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 59× (NHL – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 69

### hockey-catalogue:http:10:upcomingmatches

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 11, `no_participants` 1
- Vyradené trhy: `unclassified` 110
- Trhy bez sémantiky: 1 typov; najčastejšie (typ, počet, príklad – dôvod): `170600` 110× (BUF Sabres @ PHI Flyers – 1 | typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 12

### hockey-catalogue:http:13:upcomingmatches

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 25
- Vyradené trhy: `unclassified` 150
- Trhy bez sémantiky: 1 typov; najčastejšie (typ, počet, príklad – dôvod): `170240` 150× (Frederikshavn Whitehawks vs Esbjerg Energy – Main | typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 25

### hockey-catalogue:http:16:upcomingmatches

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 55
- Vyradené trhy: `unclassified` 165
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1035` 55× (NHL – typ trhu nie je overený), `1531` 55× (NHL – typ trhu nie je overený), `170406` 55× (NHL – typ trhu nie je overený)
- Zápasy len s čiastočným zoznamom trhov: 55

### hockey-catalogue:http:18:getsplashpods

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 11
- Vyradené trhy: `unclassified` 33
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 11× (Total – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 11× (Spread – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 11× (Money Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 11

### hockey-catalogue:http:23:markets

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 11
- Vyradené trhy: `unclassified` 33
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 11× (Total – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 11× (Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 11× (Money Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 11

### hockey-catalogue:http:27:markets

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 5
- Vyradené trhy: `unclassified` 15
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 5× (Total – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 5× (Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 5× (Money Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 5

### hockey-catalogue:http:29:markets

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 6
- Vyradené trhy: `unclassified` 18
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 6× (Total – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 6× (Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 6× (Money Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 6

### hockey-catalogue:http:32:markets

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_engine_markets` 7
- Vyradené trhy: `unclassified` 21
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `1530` 7× (Total – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `972` 7× (Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené), `973` 7× (Money Line – hokej: či sa výsledok počíta s predĺžením, nie je v zázname doložené)
- Zápasy len s čiastočným zoznamom trhov: 7

### hockey-catalogue:http:35:outrights

- Športy (natívny → scanner): `17` → icehockey
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 1
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 1

### hockey-catalogue:ws:socket-8:InPlay_26_0

- Športy (natívny → scanner): `1` → soccer, `13` → tennis, `151` → esports, `17` → icehockey, `18` → basketball, `78` → handball, `92` → tabletennis
- Kľúče trhov v arbitráži: –
- Vyradené zápasy: `no_participants` 128
- Vyradené trhy: –
- Zápasy len s čiastočným zoznamom trhov: 128


## Dôkazy úplnosti

`Coverage.declared.catalogue_entries=33` pochádza z natívneho menu, nie z počtu mapovaných fixture. Virtual Ice Hockey je položka menu, nie reálny hokej. Počet všetkých športov, zápasov a trhov celého webu ani dokončené stránkovanie nemáme; `Coverage.complete=None` a každý `Fixture.complete=False`. Pri jednom zápase nevydávame opakované `MA` layout riadky za nezávisle deklarovaný počet trhov. Regresia `test_catalogue_declaration_is_not_collected_completeness` stráži rozdiel deklarácie a zozbierania.

## Dostupné verzus zbierané

Zbierajú sa iba verejné odpovede a prichádzajúce cenové WS rámce, ktoré stránka sama načítala v používateľom vybraných kartách. Žiadny zoznam športov alebo trhov nefiltruje natívne ponuky pred kontraktom. Známe športy sa mapujú; neznáme zostávajú s pôvodným ID a ich odmietnutia sú vyššie. Neotvorené športy, súťaže, udalosti a lazily načítané skupiny nemajú automatické pokrytie. Nevykonávajú sa vlastné požiadavky, subscriptions ani stránkovací crawler.

Zber má ochranné limity: 32 kontextov kariet, 64 socketov a 12000 trhov na kontext; rozšírenie 1 milión znakov na správu, 1000 správ/6 MiB vo fronte, 128 rozpracovaných HTTP odpovedí a 50000 IT adries na socket. Receiver pripustí 512 správ/2 milióny znakov v jednej správe/8 MiB HTTP telo. Prekročenie spôsobí neplatnosť, nie tiché orezanie alebo tvrdenie úplnosti. Hlavičky, cookies, odchádzajúce aplikačné dáta a nekotované konfiguračné/štatistické témy sa nezbierajú.

## PREMATCH a LIVE

PREMATCH: záznam obsahuje Wales – Portugal, opakované HTTP snapshoty a PM cenové F rámce na nových spojeniach. HTTP ceny 6.25/5.25/1.42 sa líšia od PM 7.0/5.5/1.38. Natívna prirodzená cenová U správa nie je v týchto PREMATCH dátach potvrdená. Za behu môže cenu do arbitráže potvrdiť iba jej vlastný použiteľný PM rámec; chýbajúci výsledok sa nedoplní z HTTP. Po začiatku zápasu sa predzápasová šablóna nepoužije.

LIVE: prehľady a detail Singapur – Brazília sa uchovajú s pôvodnými trhmi a aktualizáciami. V detaile chýba dôveryhodný kickoff; TU nie je začiatok. Žiadny LIVE trh nemá priradenú sémantiku; nesmie preto vytvoriť arbitráž. Virtuálne a neznáme športy sa nezamieňajú za podporované reálne súťaže.

## Čerstvosť a obnova

Cena má pevný strop 30 s od natívneho potvrdenia; pri PREMATCH aj do kickoffu. Kontakt rozšírenia má 15 s, exportovaný deadline nesmie tento pôvodný kontakt predĺžiť. Ide o konzervatívne bezpečnostné stropy, nie namerané frekvencie zmien Bet365. Kontakty a __time neobnovujú cenu. Vypršanie súrodenca nevyraďuje čerstvý výber; neplatné alebo staré raw údaje zostávajú neklasifikované.

Medzera lokálneho seq, neznámy patch, chybný vstup, časový návrat, navigácia, zavretie socketu alebo ticho zneplatní dotknuté snímky. Kontakt ani ďalší patch ich neoživí. Nový F obnoví len svoj rozsah, po stratovej hranici a na správnom fyzickom sockete. Nejednoznačné IT nemá víťaznú poslednú položku; snímky sú nepoužiteľné. Duplicita lokálnej doručovacej dávky s rovnakým obsahom sa potvrdí bez opakovanej aplikácie; rozdielny obsah pod rovnakým seq sa odmietne. `tests_zap.py` a `tests_hub.py` pokrývajú tieto prechody.

## Sémantika trhov

Jediné pravidlo je natívny futbalový typ 40, presne výsledky 1/X/2, celkový riadny čas a doložená súťaž UEFA-NAT-LGE-A. Dôkaz: [Bet365 pravidlá výsledku zápasu](https://help.bet365.com/s/en/sportsrules/soccer/result-event-half-time) a natívny `/coupon`. Enhanced Prices 4001, BetBoost kombinácie a ich komponenty, polčasy, špeciálne formáty a všetky hokejové typy zostávajú bez sémantiky. Sedem kombinovaných cien na CO sa reprezentuje pôvodným BI; komponentové PA ostávajú označené ako neoverené samostatné ponuky a pripojené k dôkazom kombinácie.

[Pravidlá hokeja](https://help.bet365.com/s/en/sportsrules/ice-hockey) rozlišujú predĺženie, nájazdy aj súťažné výnimky. Chýba doložené spojenie konkrétnych nepomenovaných stĺpcov s týmto vyhodnotením; samotný názov „víťaz“ nestačí. Pred rozšírením pravidiel treba doplniť dôkaz pre konkrétny natívny typ, poradie tímov a výnimky. Odmietnutia a najčastejšie neklasifikované typy sú vyššie bez prepisovania počtov.

Cieľavedomé preskúmanie (23. 11. 2026, iba offline záznamy) ďalších natívnych futbalových typov skončilo bez
nového pravidla – každý dôvod odmietnutia je presný v `KNOWN_UNMAPPED` (`mapping.py`) a v dôvodoch trhov v
tabuľkách vyššie:

- **981 góly Over/Under** – stĺpce `Over` a `Under` sú v ZAP strome dva samostatné trhy (každý s jediným
  výberom); čiara je len v zástupnom riadku `PC148397568;NA=2.5` viazanom na ID výberu. Zároveň v repozitári
  niet doložených bet365 pravidiel pre vyhodnotenie gólov (rules dôkaz pokrýva len výsledok zápasu).
  Klasifikácia by si vyžadovala spojenie stĺpcov do jedného trhu a dôkaz 90-minútového rozsahu – obe chýbajú.
- **10150 oba tímy skórujú, 10544 stávka bez remízy** – kódy `N2` v riadkoch chýbajú (roly by boli len z mena
  výberu); pri 10544 navyše niet doloženého pravidla vrátenia vkladu pri remíze. Rules dôkaz v repozitári
  pokrýva výhradne výsledok zápasu (typ 40), nie tieto rodiny.
- **10114 dvojitá šanca** – kódy `N2` 1X/X2/12 sú v zázname `/partial`, ale snímka nemá viazanie trhu na súťaž
  (`EV` bez `CC`; súťaž vieznie len v `CL.L3`, ktoré classify dnes nedostáva) ani účastníkov, a vyhodnotenie
  dvojitej šance pre bet365 nie je v repozitári doložené.
- **171 / 10204 / 178002 / 178004 handicapy** – 171 sú tri samostatné stĺpce (Wales/Tie/Portugal, každý s
  vlastnou čiarou v `HD`), 10204 má viac čiar na stĺpec, 178002/178004 sú stĺpce tímov s rôznymi čiarami
  bez zrkadlového dôkazu. Konvencia `HD` remízového stĺpca ani zrkadlovosť čiar nie sú záznamom doložené
  a žiadny z nich nie je jeden trh s kompletnou sadou výsledkov. Cenová koherencia nie je dôkaz.

Strata zápasov z LIVE prehľadov (`no_participants`, `no_start`) z existujúcich polí opraviteľná nie je:
v `OVInPlay` snímke nemá ani jeden zo 188 riadkov `EV` pole `BC` (začiatok) ani `N2`/`N3` (účastníci) –
0/188 s obomi; mená sú len vo formáte „A v B“ v `NA`, ktorého rozdelenie na domáceho/hosta sa nedomýšľa
(môže závisieť od miestnych nastavení/súťaže a most aj tak takéto zápasy odmietne pre `no_start`).
Hokejový InPlay: 19/145 riadkov `EV` má `BC`, ale 0/145 `N2`+`N3`, čiže ani tu účastníkov niet.
Prematch `/partial` snímky nemajú identitu účastníkov zámerne – za behu ich dopĺňa hub `_merge` z HTTP
metadát rovnakého zápasu, čo izolované meranie nereprezentuje.

### PREČO LIVE NEMÁ ANI JEDEN KLASIFIKOVANÝ TRH (audit 26. 11. 2026, iba offline záznamy)

Zo 43 záznamov (`tests.recorded()`) je 640 zápasov, 1822 trhov a 6767 výberov (6336 s kurzom); sémantiku má
jeden trh (typ 40, `/coupon`). Dôvody sú dve nezávislé vrstvy:

- **Vrstva zápasu** – 419 zo 640 zápasov (711 trhov, 39 %) sa do klasifikácie vôbec nedostane: `no_participants`
  381, `sport_unmapped` 34, `started` 3, `no_start` 1. Týka sa to všetkých LIVE prehľadov (116 + 120 + 128
  zápasov) a izolovaných `/partial` snímok.
- **Vrstva trhu** – zo zvyšných 1111 trhov nemá doložený význam 1110: chýbajúce pravidlo pre natívny typ
  (1166 trhov v celom súbore), hokejové predĺženie (393), rebríky rozsahov gólov (190), kombinované ponuky
  (34), ohlásené trhy bez výsledkov (14), presné skóre (6), handicapové stĺpcové tvary (10), rozdelené stĺpce
  Over/Under (4), ostatné (4).

LIVE **prehľady** nenesú kódy výsledkov (`N2`): `OVInPlay` má 0 z 542 riadkov `PA` s `N2`, hokejové `InPlay`
0 z 261 a 0 z 305. Detail `6V…` kódy má, ale len pre 9 riadkov (`1777` 1/X/2, `10115` 1X/X2/12, `10161` 1/X/2),
a práve preto kódy samé nestačia: trojcestný výsledok zápasu (`1777`) a výsledok 1. polčasu (`10161`) majú
**rovnakú** sadu `1/X/2`. Register `CL.MR` (`1777$1¬X¬2$3`) nie je náhradou – ten istý typ sa v ňom vyskytuje
vo viacerých skupinách a pri `1778` nesúhlasí počet výsledkov s počtom kódov. Pole obdobia/rozsahu chýba
(`MG.OT` je `0`/`1` aj pri trhoch prvého polčasu), takže obdobie je doložené len lokalizovaným názvom trhu,
čo dôkaz nie je. Preto typy `1777` (výsledok zápasu LIVE) a `1778` (názov sa mení so skóre, „7. gól“)
ostávajú bez sémantiky a ich dôvod je v `KNOWN_UNMAPPED`; detail navyše bridge odmieta pre chýbajúci
začiatok (`no_start`).

**Oprava straty údaja (nie klasifikácia):** snímka `InPlay` nemá `MG`, takže natívny typ trhu sa strácal
(51 trhov malo `type_id=None`). Typ sa teraz berie z `MA.ID` hlavičky trhu, ktorá deklaruje počet stĺpcov
`CN`; hlavička stĺpca (`MA` s číselným ID a bez `CN`, napr. `ID=1;NA=Singapur`) typom nie je. Po oprave
nesie typ `1777` 48 trhov (19 + 29) a `1778` 3 trhy (2 + 1), teda 51 trhov, ktoré predtým mali `type_id=None`;
klasifikácia sa nemení, preto stĺpec „Trhy so sémantikou“ ostáva 0 a mení sa iba počet typov v riadku
`hockey-live:ws:socket-7:InPlay_26_0` (10 → 9).
Regresia: `tests_mapping.test_inplay_header_keeps_native_market_type` a
`tests_mapping.test_column_header_id_is_not_a_market_type`.

### Profily vyhodnotenia stávok (D5 fáza 2, `surebet/settlement_profiles.py`)

| Šport | Rodina | Doložené faktory | Dôkaz |
|---|---|---|---|
| futbal | h2h | postponement: neznáme, regulation_vs_overtime: **regulation** (90 min) | `COVERAGE.md:442` (natívny typ 40; pravidlá výsledku zápasu) |
| futbal | dc | regulation_vs_overtime: neznáme (pravidlá dvojitej šance nedoložené osobitne), postponement: neznáme | `COVERAGE.md:442` |
| futbal | totals | regulation_vs_overtime: neznáme, postponement: neznáme | `COVERAGE.md:442` |
| futbal | ah | regulation_vs_overtime: neznáme, postponement: neznáme | `COVERAGE.md:442` |
| hokej | h2h | regulation_vs_overtime: neznáme (typy bez doloženého spojenia s pravidlami predĺženia) | `COVERAGE.md:444` (hokejové pravidlá, chýba spojenie s typom) |
| tenis | h2h | retirement: neznáme, player_not_starting: neznáme, min_duration: neznáme | `COVERAGE.md:444` (žiadne iné doložené pravidlá) |

Futbalový riadny čas (1X2 90 min) je jediný doložený faktor Bet365; všetky páry sú preto
`unverified` (žiadne schválenie v `APPROVALS`). Detaily: `docs/settlement-profiles.md`.

## Neznáme, medzery a nepodporované

- Integrácia nie je overená úspešným cenovým zberom zo živého webu. Verejný web bol dostupný, jeho skúšané cenové sockety však skončili bez cien; dôvod nie je určený.
- Prirodzené PREMATCH cenové U, dôvod reconnectov, globálna upstream verzia/sekvencia a limity reálnej služby zostávajú neznáme. Lokálna seq dokazuje len prenos rozšírenie → receiver, nie úplnosť bookmakerovho upstreamu.
- Pôvodný hokejový HAR a nové snímky poskytujú viac alternatívnych a skupinových trhov, ale nie nezávislý dôkaz úplného detailu každej položky katalógu.
- Pasívny collector vyžaduje otvorené karty a je zámerne bez pollingového alebo automatického obnovovacieho fallbacku. Po 401/403/429 alebo challenge sa zber tejto cesty zastaví.

## Ako meranie zopakovať

Z koreňa projektu s aktivovaným venv spusti `python -m surebet.ingestion evidence bet365` a po zmene mapovania nahraď celý generovaný blok. Potom spusti `python -m surebet.tests` a `python .omp/skills/bookmaker-integration/scripts/check_integration.py bet365`. Živý zber je samostatné ručné overenie podľa `INTEGRATION.md`: receiver, načítať rozšírenie, zapnúť iba vlastnú verejnú kartu a porovnať jej natívne zmeny so stavom. `python -m surebet.ingestion status` pri neúplnosti zámerne nevracia zelené potvrdenie.
