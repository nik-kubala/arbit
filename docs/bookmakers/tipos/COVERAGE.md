# TIPOS – pokrytie

26. 12. 2026 · offline · [`tests.recorded()`](../../../surebet/bookmakers/tipos/tests.py) · `906539cd`

## Zhrnutie

Tabuľka zahŕňa PREMATCH zoznamy a detail, in-play zoznamy a správy z `livehub`. Sondy určené výlučne na
zistenie typov trhov sa do počtov nepridávajú. Riadky môžu zahŕňať rovnaké zápasy.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| events_28.json.gz | 20 (0) | 1 | 2 | 4941 | 182 | 33208 (33208) | 2567 (66) | 19 / 2567 / 8723 |
| events_31.json.gz | 20 (0) | 1 | 4 | 1286 | 42 | 3775 (3775) | 1104 (32) | 18 / 1104 / 2608 |
| events_2.json.gz | 20 (0) | 1 | 11 | 491 | 24 | 1657 (1657) | 345 (10) | 12 / 345 / 690 |
| events_5.json.gz | 20 (0) | 1 | 2 | 2527 | 57 | 7941 (7941) | 1488 (33) | 19 / 1488 / 3292 |
| events_41.json.gz | 20 (0) | 1 | 9 | 462 | 24 | 1044 (1044) | 291 (12) | 19 / 291 / 582 |
| events_43.json.gz | 20 (0) | 1 | 2 | 283 | 7 | 566 (566) | 283 (7) | 20 / 283 / 566 |
| events_54.json.gz | 20 (0) | 1 | 4 | 487 | 23 | 1377 (1377) | 465 (21) | 17 / 465 / 1260 |
| events_42.json.gz | 15 (0) | 1 | 3 | 253 | 21 | 805 (805) | 0 (0) | 0 / 0 / 0 |
| event_2968621.json.gz | 1 (0) | 1 | 1 | 109 | 40 | 279 (279) | 90 (32) | 1 / 90 / 202 |
| live_1.json.gz | 64 (64) | 11 | 31 | 166 | 31 | 370 (361) | 149 (21) | 49 / 144 / 313 |
| live_2.json.gz | 63 (63) | 10 | 30 | 169 | 31 | 378 (369) | 149 (21) | 49 / 144 / 313 |
| live_3.json.gz | 63 (63) | 10 | 30 | 169 | 31 | 378 (369) | 149 (21) | 49 / 144 / 313 |
| hub_stream.json.gz | 5 (5) | 5 | 5 | 261 | 174 | 686 (657) | 126 (67) | 5 / 126 / 277 |

## Dôkazy úplnosti

`_prematch_coverage()` sleduje deklarované počty a chýbajúce športy, zápasy a trhy. In-play počíta dostupné
detaily proti zoznamu. Úplnosť oboch režimov voči aktuálnej ponuke je NEOVERENÁ.

## Dostupné verzus zbierané

Zoznam závisí od rozsahu `GameIds`. Zmena `UnpaginatedEventCount` počas stránkovania bráni odstráneniu
chýbajúcich zápasov. Samostatnou medzerou v in-play je chýbajúci detail SignalR.

## PREMATCH a LIVE

PREMATCH: automatické prechádzanie športov a strán. In-play: pri kladnom `TIPOS_LIVE_SEC` zoznam a podľa
konfigurácie aj odber `eventDetailChanged`. Meranie prebehlo len na lokálnych vstupoch.

## Čerstvosť a obnova

V `legacy` je PREMATCH `max_age` dvojnásobkom `cycle_sec`, v `unified_300s` ho určuje spoločná politika. Pre
in-play zoznam platí `max(10, 4 × live_sec)` sekúnd. Chýbajúcu stránku rieši
`tests.py::test_late_missing_page_keeps_only_real_confirmations`.

## Sémantika trhov

`mapping.RULES` porovnáva šport, typ, názov a roly podľa herného plánu, najmä článkov 11 a 14. Pri futbale
(`28`) odlišuje výsledok `19`, dvojtip `20` a stávku bez remízy `21`.

## Neznáme, medzery a nepodporované

Zostáva porovnať `DetailCount` so skutočným počtom trhov pri rozšírení filtra a zmerať čas medzi dvoma
potvrdeniami toho istého výberu. V in-play treba rozlíšiť zoznam a overený odber detailu.

## Ako meranie zopakovať

Z koreňa repozitára v Bash alebo Zsh s Pythonom 3.13 v `PATH`. Filter ponechá iba tabuľku.

```sh
repo=$PWD
work=$(mktemp -d)
(
  set -o pipefail
  cd "$work" || exit 1
  env -i HOME="$work" PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" \
    python -m surebet.ingestion evidence tipos | awk '/^\|/'
)
```
