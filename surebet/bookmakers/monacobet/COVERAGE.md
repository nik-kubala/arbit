# MonacoBetSK – pokrytie

## Zhrnutie

13. 12. 2026, 11:38:18–11:39:37 CET, jeden natívny zberač. `runtime.runner` → `OddsStore`: všetkých 18 športov a 2 289 zápasov deklarovaných v tomto odpočte. Úplnosť trhu ani ponuky mimo koreňa nie je preukázaná.

## Overené športy, súťaže, zápasy a trhy

`python -m surebet.ingestion evidence monacobet` meria iba uložené výrezy. Ten istý zápas sa opakuje v rôznych časoch, preto sa riadky nesčítavajú.

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| overview | 3 (0) | 3 | 3 | 54 | 19 | 115 (109) | 40 (15) | 2 / 37 / 93 |
| indoor | 4 (0) | 4 | 4 | 107 | 32 | 233 (175) | 102 (28) | 4 / 74 / 163 |
| detail | 1 (0) | 1 | 1 | 158 | 106 | 636 (624) | 105 (59) | 1 / 99 / 387 |
| update | 1 (0) | 1 | 1 | 158 | 106 | 636 (624) | 105 (59) | 1 / 99 / 387 |

### overview

- Športy (natívny → scanner): `OR` → NEZMAPOVANÝ, `S` → soccer, `TT` → tabletennis
- Kľúče trhov v arbitráži: `totals` 6, `away_totals` 5, `home_totals` 5, `x:h2h&totals` 4, `1h_totals` 3, `away_1h_totals` 3, `home_1h_totals` 3, `h2h` 2, `1h_btts` 1, `1h_h2h` 1, `btts` 1, `dc` 1, `dnb` 1, `pts_totals` 1
- Vyradené zápasy: `sport_unmapped` 1
- Vyradené trhy: `no_offered_selection` 3, `unclassified` 3
- Trhy bez sémantiky: 3 typov; najčastejšie (typ, počet, príklad – dôvod): `576` 1× (Next {!goalnr} goal – neoverený typ, variant alebo zostava výsledkov), `663` 1× (Home to win both halves – neoverený typ, variant alebo zostava výsledkov), `664` 1× (Away to win both halves – neoverený typ, variant alebo zostava výsledkov)
- Zápasy len s čiastočným zoznamom trhov: 3

### indoor

- Športy (natívny → scanner): `B` → basketball, `H` → icehockey, `HB` → handball, `V` → volleyball
- Kľúče trhov v arbitráži: `away_rt_totals` 10, `home_rt_totals` 10, `pts_totals` 10, `rt_totals` 9, `1h_pts_totals` 5, `away_1h_pts_totals` 5, `home_1h_pts_totals` 5, `away_pts_totals` 3, `h2h_regtime` 3, `home_pts_totals` 3, `1h_h2h` 2, `dc` 2, `dnb` 2, `h2h` 2, `x:h2h_regtime&rt_totals` 2, `rt_btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `no_offered_selection` 28, `unclassified` 5
- Trhy bez sémantiky: 4 typov; najčastejšie (typ, počet, príklad – dôvod): `612` 2× (612 – neoverený typ, variant alebo zostava výsledkov), `374` 1× (Highest scoring quarter – neoverený typ, variant alebo zostava výsledkov), `578` 1× ({!goalnr} goal – neoverený typ, variant alebo zostava výsledkov), `590` 1× (590 – neoverený typ, variant alebo zostava výsledkov)
- Zápasy len s čiastočným zoznamom trhov: 4

### detail

- Športy (natívny → scanner): `S` → soccer
- Kľúče trhov v arbitráži: `totals` 6, `away_totals` 5, `corners_totals` 5, `home_totals` 5, `2h_totals` 4, `x:1h_h2h&h2h&totals` 4, `x:h2h&totals` 4, `1h_corners_totals` 3, `1h_totals` 3, `away_1h_totals` 3, `away_2h_totals` 3, `home_1h_totals` 3, `home_2h_totals` 3, `x:1h_h2h&h2h&1h_totals` 3, `1h_btts` 1, `1h_corners_eh` 1, `1h_corners_oddeven` 1, `1h_corners_range` 1, `1h_dc` 1, `1h_dnb` 1, `1h_h2h` 1, `1h_oddeven` 1, `1h_range` 1, `2h_btts` 1, `2h_dc` 1, `2h_dnb` 1, `2h_h2h` 1, `2h_oddeven` 1, `2h_range` 1, `ah` 1, `away_1h_corners_range` 1, `away_corners_range` 1, `away_corners_totals` 1, `away_oddeven` 1, `away_range` 1, `btts` 1, `corners_eh` 1, `corners_oddeven` 1, `corners_range` 1, `dc` 1, `dnb` 1, `h2h` 1, `home_1h_corners_range` 1, `home_corners_range` 1, `home_corners_totals` 1, `home_oddeven` 1, `home_range` 1, `oddeven` 1, `range` 1, `x:1h_h2h&1h_btts` 1, `x:1h_h2h&1h_totals` 1, `x:1h_h2h&h2h` 1, `x:2h_h2h&2h_btts` 1, `x:2h_h2h&2h_totals` 1, `x:h2h&btts` 1, `x:totals_2.5&btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 53, `no_offered_selection` 6
- Trhy bez sémantiky: 47 typov; najčastejšie (typ, počet, príklad – dôvod): `1167` 5× (Total Cards – neoverený typ, variant alebo zostava výsledkov), `223` 3× (Double chance & total – neoverený typ, variant alebo zostava výsledkov), `1164` 1× (Booking 1x2 – neoverený typ, variant alebo zostava výsledkov), `1170` 1× (Exact bookings – neoverený typ, variant alebo zostava výsledkov), `1171` 1× (Home exact bookings – neoverený typ, variant alebo zostava výsledkov), `1172` 1× (Away exact bookings – neoverený typ, variant alebo zostava výsledkov), `1173` 1× (Sending off – neoverený typ, variant alebo zostava výsledkov), `1174` 1× (Home sending off – neoverený typ, variant alebo zostava výsledkov), `1175` 1× (Away sending off – neoverený typ, variant alebo zostava výsledkov), `1176` 1× (1st half - booking 1x2 – neoverený typ, variant alebo zostava výsledkov), `1183` 1× (1st half - Home exact bookings – neoverený typ, variant alebo zostava výsledkov), `1184` 1× (1st half - Away exact bookings – neoverený typ, variant alebo zostava výsledkov)

### update

- Športy (natívny → scanner): `S` → soccer
- Kľúče trhov v arbitráži: `totals` 6, `away_totals` 5, `corners_totals` 5, `home_totals` 5, `2h_totals` 4, `x:1h_h2h&h2h&totals` 4, `x:h2h&totals` 4, `1h_corners_totals` 3, `1h_totals` 3, `away_1h_totals` 3, `away_2h_totals` 3, `home_1h_totals` 3, `home_2h_totals` 3, `x:1h_h2h&h2h&1h_totals` 3, `1h_btts` 1, `1h_corners_eh` 1, `1h_corners_oddeven` 1, `1h_corners_range` 1, `1h_dc` 1, `1h_dnb` 1, `1h_h2h` 1, `1h_oddeven` 1, `1h_range` 1, `2h_btts` 1, `2h_dc` 1, `2h_dnb` 1, `2h_h2h` 1, `2h_oddeven` 1, `2h_range` 1, `ah` 1, `away_1h_corners_range` 1, `away_corners_range` 1, `away_corners_totals` 1, `away_oddeven` 1, `away_range` 1, `btts` 1, `corners_eh` 1, `corners_oddeven` 1, `corners_range` 1, `dc` 1, `dnb` 1, `h2h` 1, `home_1h_corners_range` 1, `home_corners_range` 1, `home_corners_totals` 1, `home_oddeven` 1, `home_range` 1, `oddeven` 1, `range` 1, `x:1h_h2h&1h_btts` 1, `x:1h_h2h&1h_totals` 1, `x:1h_h2h&h2h` 1, `x:2h_h2h&2h_btts` 1, `x:2h_h2h&2h_totals` 1, `x:h2h&btts` 1, `x:totals_2.5&btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 53, `no_offered_selection` 6
- Trhy bez sémantiky: 47 typov; najčastejšie (typ, počet, príklad – dôvod): `1167` 5× (Total Cards – neoverený typ, variant alebo zostava výsledkov), `223` 3× (Double chance & total – neoverený typ, variant alebo zostava výsledkov), `1164` 1× (Booking 1x2 – neoverený typ, variant alebo zostava výsledkov), `1170` 1× (Exact bookings – neoverený typ, variant alebo zostava výsledkov), `1171` 1× (Home exact bookings – neoverený typ, variant alebo zostava výsledkov), `1172` 1× (Away exact bookings – neoverený typ, variant alebo zostava výsledkov), `1173` 1× (Sending off – neoverený typ, variant alebo zostava výsledkov), `1174` 1× (Home sending off – neoverený typ, variant alebo zostava výsledkov), `1175` 1× (Away sending off – neoverený typ, variant alebo zostava výsledkov), `1176` 1× (1st half - booking 1x2 – neoverený typ, variant alebo zostava výsledkov), `1183` 1× (1st half - Home exact bookings – neoverený typ, variant alebo zostava výsledkov), `1184` 1× (1st half - Away exact bookings – neoverený typ, variant alebo zostava výsledkov)

## Dôkazy úplnosti

Samostatný menovateľ je súčet `categories[].count`, nie veľkosť zoznamu z adaptéra. Po spracovaní 18 strán športov a 56 dávok detailov: 18/18 športov, 2 289/2 289 udalostí, 0 čakajúcich, 0 čiastočných. Získané: 547 súťaží, 110 101 trhov, 386 638 výberov, 373 155 v ponuke. Pre posledné štyri počty nepoznáme nezávislý menovateľ. `oddsCount=863` pri 513778331 nezodpovedá 158 trhom ani 636 výberom, takže ho zaň nepovažujeme.

## Dostupné verzus zbierané

Skorší prieskum o 11:30:20: súčet 2 290, iba futbal 769/769. Medzi týmto a plným prechodom sa ponuka zmenila, preto rozdiel nie je dôkazom straty. V kontrolnej päťdesiatke sa našlo všetkých 50 ID a 17 018 výberov. Prvý plný prechod zanechal v úložisku snapshot a 174 delt, bez chyby `collect()`.

## PREMATCH a LIVE

PREMATCH potvrdený reálnym čítaním. LIVE 0, nie je implementovaný. Vzorka obsahuje aj budúce udalosti s natívnym `live=true`, ktoré nie sú prebiehajúcimi zápasmi.

## Čerstvosť a obnova

Medián veku potvrdenia na konci prvého prechodu 49,6 s, maximum 75,7 s; 0 expirácií pri 120 s. Nie je to vek pre publikáciu. V ďalšej vzorke 400 znova potvrdených udalostí a 3 407 zmien cien na rovnakom `(id, bc:sv, tt)`, napr. 513788531 / 873:total=4.5 / 51228: 17,14 → 17,35. Reálne zmeny počas výpadku sa nemerali. Offline overené odmietnutie staršej odpovede, neúplný detail, STOP a obnova snímky.

## Sémantika trhov

Ranný základ (iba 1X2): 768/110 101 trhov, 109 333 bez sémantiky. Druhé rozšírenie pokrýva aj doložené varianty S, H, HB, B, TT a V podľa tabuľky v INTEGRATION.md. Nie každá sémantika sa exportuje do výpočtu. Zmeraný večerný beh a rozdiely veľkosti ponuky sú vo VERIFICATION.md.

## Neznáme, medzery a nepodporované

Všetky natívne športy sa prenášajú, ale len S, H, T, TT, V, B a HB majú priradený šport scannera. SH a SK sa nezlučujú s H a B. Neoverené sú napríklad celé a štvrťové čiary, 2. polčas / 4. štvrtina basketbalu, hokejové OT+nájazdy (bc 353/354) a špeciály. Neznámy je rozsah ďalších príloh a zmeny medzi odpočtami. `status` preto hlási medzeru aj pri úplnom prechode.

## Ako meranie zopakovať

Offline: `python -m surebet.ingestion evidence monacobet`. Na existujúcom schválenom exporte `python -m surebet.ingestion status --file ingest_status.json` a `python -m surebet.ingestion explain monacobet <id> --url <url>`. Porovnať po dobehnutí prechodu, nie počas dopĺňania detailov.
