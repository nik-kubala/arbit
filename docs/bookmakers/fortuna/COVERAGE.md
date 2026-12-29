# Fortuna SK – pokrytie

26. 12. 2026 · offline · [`tests.recorded()`](../../../surebet/bookmakers/fortuna/tests.py) · `906539cd`

## Zhrnutie

Vstupy zahŕňajú prehľady, detaily a prehratie správ WebSocket. Viac riadkov môže opisovať tú istú udalosť. Pri
chýbajúcej štruktúre zápasu ju `tests.py` odvodzuje z dostupných trhov.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| detail_1xn-014.json.gz | 1 (0) | 1 | 1 | 1706 | 193 | 2796 (2791) | 128 (60) | 1 / 128 / 360 |
| detail_1xn-022.json | 1 (0) | 1 | 1 | 166 | 55 | 418 (418) | 81 (23) | 1 / 81 / 179 |
| detail_1xn-027.json | 1 (0) | 1 | 1 | 214 | 95 | 612 (607) | 102 (47) | 1 / 102 / 292 |
| detail_live_1xn-28z.json | 1 (1) | 1 | 1 | 26 | 11 | 57 (57) | 24 (9) | 1 / 24 / 50 |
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

## Dôkazy úplnosti

PREMATCH: `_prematch_coverage()` počíta známe predzápasové udalosti, športy a turnaje. In-play má vlastný
zoznam odberov. Pre oba režimy chýba súbežné meranie deklarovanej a získanej ponuky; úplnosť je NEOVERENÁ.

## Dostupné verzus zbierané

Natívny prehľad má menší rozsah než detail. `Coverage.gaps` hlási obmedzenia režimom, športmi a turnajmi.
In-play sa navyše môže obmedziť cez `FORTUNA_LIVE_MAX_FIXTURES`.

## PREMATCH a LIVE

PREMATCH sa obnovuje z REST. Voliteľná vetva in-play používa `LiveSync` na zosúladenie snímok a správ o
zmenách. Offline tabuľka dokladá mapovanie oboch režimov.

## Čerstvosť a obnova

Scanner počíta `expired` zo všetkých uložených zápasov, keď `now > confirmed_at + max_age`. V režime
`unified_300s` je limit kandidáta 300 s, v `legacy` je to `FORTUNA_MAX_AGE_FACTOR × max(60 s, interval kanála)`.
Detail a hlavný prehľad posúvajú čas zápasu. Typovaný vedľajší prehľad potvrdí len vrátené trhy. Aj pri
`expired` môže Scanner použiť čerstvý trh; ostatné starnú podľa vlastného potvrdenia.

`overdue` sleduje prekročenie termínu hlavného kanála pri plánovateľných zápasoch. `relevant` znamená, že
zápas má podporovaný trh. V režime `balanced` s platným neprázdnym prekryvom Fortuny môže taký zápas bez
vlastného záznamu a bez boostu dostať cieľ detailu 7 200 s; pri `unified_300s` a zapnutom `fit` môže využiť
voľnú kapacitu od 3 600 s. Pri strate signálu sa cieľ prepočíta. Začaté alebo zatvorené zápasy môžu zostať
v uloženom zozname aj mimo plánu. Pri podozrení na výpadok over aj posledný pokus, chyby a čas ďalšej obnovy.

Po prehľade adaptér použije pôvodné mapovanie iba pri totožnej hlavičke aj objekte trhu na rovnakej pozícii
a nezmenenom čase a limite platnosti. Overuje to `tests.py::test_prematch_reuses_only_unchanged_markets_after_overview`.

## Sémantika trhov

`mapping.py` rozlišuje výsledok, dvojtip, súčty, hendikepy aj trhy jednotlivých častí zápasu. Typ, roly a
obdobie musia byť zlučiteľné. Chýbajúci dôkaz zostáva v `Market.note`.

## Neznáme, medzery a nepodporované

Zmerať treba oneskorenie prehľadu voči detailu, počet ešte nenačítaných turnajov a podiel in-play odberov s
použiteľnou snímkou po výpadku.

## Ako meranie zopakovať

Z koreňa repozitára v Bash alebo Zsh s Pythonom 3.13 v `PATH`. Filter ponechá iba tabuľku.

```sh
repo=$PWD
work=$(mktemp -d)
(
  set -o pipefail
  cd "$work" || exit 1
  env -i HOME="$work" PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" \
    python -m surebet.ingestion evidence fortuna | awk '/^\|/'
)
```
