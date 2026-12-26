# Tipsport SK – pokrytie

26. 12. 2026 · offline · [`tests.recorded()`](../../../surebet/bookmakers/tipsport/tests.py) · `906539cd`

## Zhrnutie

Tabuľka vznikla cez `tests.recorded()` a `HubSource` prijímača rozšírenia. PREMATCH odpovede sa vyhodnocujú
jednotlivo a in-play zahŕňa prehratie zmien. Samostatný zdroj `prematch-cdp` sa týmto postupom nemeria.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| live/entities_snapshot + odds_snapshot + updates_tezt.jsonl | 68 (68) | 9 | 35 | 207 | 36 | 451 (409) | 118 (17) | 35 / 104 / 215 |
| live/live_capture_2026-11-05.jsonl | 100 (100) | 9 | 53 | 328 | 39 | 691 (618) | 228 (20) | 67 / 209 / 429 |
| prematch/match_detail_8424987.json | 1 (0) | 1 | 1 | 14 | 9 | 40 (40) | 12 (7) | 1 / 12 / 35 |
| prematch/top_matches_context.json | 29 (0) | 3 | 7 | 56 | 3 | 139 (139) | 0 (0) | 0 / 0 / 0 |
| prematch/offers/competition_6021.json | 8 (0) | 1 | 1 | 16 | 1 | 40 (39) | 8 (1) | 8 / 8 / 24 |
| prematch/offers/competition_9703.json | 5 (0) | 1 | 1 | 10 | 1 | 25 (24) | 5 (1) | 5 / 5 / 15 |
| prematch/offers/esporty_188.json | 54 (0) | 1 | 18 | 52 | 1 | 104 (102) | 50 (1) | 49 / 49 / 98 |
| prematch/offers/florbal_14.json | 8 (0) | 1 | 2 | 16 | 1 | 40 (39) | 0 (0) | 0 / 0 / 0 |
| prematch/offers/supersport_20.json | 21 (0) | 1 | 3 | 42 | 1 | 105 (92) | 21 (1) | 17 / 17 / 51 |

## Dôkazy úplnosti

V `prematch-cdp` sú `matchesTotalCount` počty len za pozorované športy a `Coverage.complete=None`. In-play
prijímač pozná stav odberov rozšírenia. Celkové pokrytie oboch režimov je NEOVERENÉ.

## Dostupné verzus zbierané

V CDP zoznam a pohľady vracajú čiastočné ceny. Úplný detail vyžaduje všetky tabuľky deklarované cez
`GROUP_ALL`. Pri rozšírení sa navyše rozsah obmedzuje na prijaté pohľady.

## PREMATCH a LIVE

PREMATCH z Gateway používa automatický plán zoznamov, pohľadov a detailov. Starší prijímač oddeľuje PREMATCH
snímky od in-play správ. Offline riadky pochádzajú z druhej cesty.

## Čerstvosť a obnova

Pri `prematch-cdp` je časom trhu najstaršie potvrdenie jeho buniek. Základ platnosti PREMATCH je 300 s, pre
in-play v `hub_source.py` 30 s. Čiastočný riadok rieši
`tests_cdp_source.py::test_partial_row_never_confirms_missing_peer`.

## Sémantika trhov

Pravidlá `mapping.RULES` rozlišujú napríklad `WINNER_WHOLE_MATCH` z prehľadu a `WINNER_3W` z detailu.
Rozhodujú aj šport, názov tabuľky a sada výsledkov. Riadny čas a víťaz do rozhodnutia vyžadujú odlišný dôkaz.

## Neznáme, medzery a nepodporované

Chýba samostatné porovnanie údajov `prematch-cdp` s deklaráciami športov a vekmi jednotlivých buniek. Pri
in-play treba zmerať rozsah aktívnych odberov a obnovu po výpadku.

## Ako meranie zopakovať

Z koreňa repozitára v Bash alebo Zsh s Pythonom 3.13 v `PATH`. Filter ponechá iba tabuľku.

```sh
repo=$PWD
work=$(mktemp -d)
(
  set -o pipefail
  cd "$work" || exit 1
  env -i HOME="$work" PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" \
    python -m surebet.ingestion evidence tipsport | awk '/^\|/'
)
```
