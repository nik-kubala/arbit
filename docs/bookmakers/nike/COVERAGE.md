# Niké – pokrytie

26. 12. 2026 · offline · [`tests.recorded()`](../../../surebet/bookmakers/nike/tests.py) · `906539cd`

## Zhrnutie

`tests.recorded()` odovzdá vstupy cez `CaptureSource.accept()` a vyhodnotí výslednú dávku PREMATCH. Riadok
predstavuje zlúčený stav zoznamov a detailov. Počet obnov na webe sa nemeral.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch | 4 (0) | 1 | 2 | 178 | 54 | 575 (573) | 114 (29) | 4 / 114 / 312 |

## Dôkazy úplnosti

Pre detail sa kontroluje správny tvar stávok, zhoda ich počtu s `betCount` a predzápasový stav.
`Coverage.complete=False`: počty zo zoznamov a detailov neposkytujú nezávislý počet všetkých zápasov Niké.

## Dostupné verzus zbierané

Zberač otáča menu a plánuje jednotlivé detaily. `pending.fixtures` zahŕňa zápasy bez dostatočne nového
pozorovania. Simulované udalosti rozpoznané filtrom SRL sú mimo zberu.

## PREMATCH a LIVE

PREMATCH využíva zoznamy a detail NikeOne. `INFO.live=False`; príznak `isLive` pri mapovaní uzatvorí
predzápasovú kópiu. In-play kurzy sa samostatne nezbierajú.

## Čerstvosť a obnova

`mapping.effective_max_age()` používa v `legacy` základ 120 s, v `unified_300s` spoločný limit kandidátov.
Nový zoznam neobnoví chýbajúce trhy. Príslušný test:
`tests.py::test_repeated_overview_only_confirms_returned_markets`.

## Sémantika trhov

Pravidlá v `mapping.py` rozlišujú napríklad futbalový výsledok `361` a výsledok prvého polčasu `223`. V hokeji
je `363` riadny čas a `324` víťaz do rozhodnutia. Samotné ID typu nestačí bez zhody tipov.

Syntetická kontrola `test_min_multiple_reused_bet_id_keeps_tip_sets_per_definition` pokrýva súbeh
typu `122` (oba tímy dajú gól) a dvojtipu typu `361` po neúplnom detaile s rovnakým `betId`.
Tip `52` z dvojtipu nedokazuje zákaz na type `122`. Testy `test_min_multiple_gap_*` pokrývajú
aj úplný a čiastočný návrat po prázdnom súpise či inom `betId`, rozdelený trh, opätovné použitie ID,
poradie odpovedí a prekročenie limitu pamäte. Syntetické prípady nie sú súčasťou počtov vyššie.

Pred rozdelením trhov malo zo 166 natívnych stávok v `prematch.json.gz` 165 hodnotu
`minMultiple=0`, jedna `5`, žiadna `1`. V `prematch-extra.json.gz` chýbalo minimum vo všetkých
79 stávkach. Z týchto záznamov nemožno odvodiť povolenie sólo pri nule. Jednotka v testoch
`test_min_multiple_order_*` a `test_min_multiple_roster_*` je syntetická. Druhá skupina overuje
aj všetky poradia prázdneho a plného súpisu z rovnakého času s čiastočným návratom, kratšiu
mriežku zo zoznamu a skutočný výpočet príležitosti z exportu. Test dvojtipu používa upravenú basketbalovú mriežku
typu `365` zo záznamu: základ má význam, tipy `52` a `53` ostávajú bez klasifikácie.

## Neznáme, medzery a nepodporované

Pri porovnaní s katalógom treba oddeliť neprejdené menu od nedokončených detailov a preveriť zápasy, pri
ktorých sa medzi dvoma snímkami zmenil štart.

## Ako meranie zopakovať

Z koreňa repozitára v Bash alebo Zsh s Pythonom 3.13 v `PATH`. Filter ponechá iba tabuľku.

```sh
repo=$PWD
work=$(mktemp -d)
(
  set -o pipefail
  cd "$work" || exit 1
  env -i HOME="$work" PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" \
    python -m surebet.ingestion evidence nike | awk '/^\|/'
)
```
