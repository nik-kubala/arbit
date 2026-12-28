# SYNOTtip – pokrytie

26. 12. 2026 · offline · [`tests.recorded()`](../../../surebet/bookmakers/synottip/tests.py) · `906539cd`

## Zhrnutie

`tests.recorded()` dekóduje samostatné predzápasové detaily a mapuje ich na kontrakt. Každý riadok opisuje
jeden vstup. Z týchto detailov nemožno odvodiť počet strán ani všetkých súťaží.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch_ext_3925289.json.gz | 1 (0) | 1 | 1 | 194 | 110 | 754 (754) | 129 (50) | 1 / 129 / 441 |
| probe_ext_3906268.json.gz | 1 (0) | 1 | 1 | 74 | 34 | 202 (202) | 67 (29) | 1 / 67 / 151 |
| probe_ext_3966550.json.gz | 1 (0) | 1 | 1 | 72 | 54 | 185 (185) | 44 (26) | 1 / 44 / 101 |
| probe_ext_3990278.json.gz | 1 (0) | 1 | 1 | 65 | 29 | 141 (141) | 53 (21) | 1 / 53 / 109 |
| probe_ext_3993929.json.gz | 1 (0) | 1 | 1 | 12 | 12 | 28 (28) | 8 (8) | 1 / 8 / 16 |

## Dôkazy úplnosti

PREMATCH: zdroj porovnáva `UnpaginatedEventCount` s počtom rôznych zápasov v dávke športu. Pre zápas je
potrebná zhoda `DetailCount` s počtom trhov. Nezávislé porovnanie celého katalógu je NEOVERENÉ.

## Dostupné verzus zbierané

Zoznam žiada konkrétne `GameIds`. `AvailableGames` môže hlásiť ďalšie typy. Pri nesúvislých stránkach alebo
dosiahnutí limitu pred koncom zoznamu chýba dôkaz o stiahnutí zápasu.

## PREMATCH a LIVE

PREMATCH má zoznamy a detail, v tabuľke sú iba detaily. In-play sa nezbiera (`INFO.live=False`); `IsLive`
bráni použitiu staršej predzápasovej kópie.

## Čerstvosť a obnova

`CaptureSource._ttl()` používa 360 s v režime `legacy` alebo spoločný limit v `unified_300s`. Užší zoznam
neposúva čas chýbajúcich trhov. Gateway vyžaduje aspoň jeden otvorený trh s ponúkaným výberom
a vlastným platným potvrdením pred štartom zápasu. Pri expirácii posledného takého trhu je zdroj
`stale` už na hranici TTL, aj keď prišla hlavička zápasu alebo hlásenie zberača. Vek presného výberu
sa pri publikácii posudzuje samostatne. [Scenáre obnovy](VERIFICATION.md#prehratie-po-reštarte).

## Sémantika trhov

Vo futbale znamená typ `19` výsledok zápasu, `64` výsledok prvého polčasu a `25` počet gólov. Pravidlá v
`mapping.RULES` vyžadujú aj zhodu názvu a výsledkov. Samotné spoločné číslo typu s TIPOS nestačí.

## Neznáme, medzery a nepodporované

Overiť treba rozsah športov z katalógu a počty trhov po plnom a filtrovanom prechode. Pri nezhode treba
oddeliť chýbajúci typ od zmeny ponuky počas stránkovania.

## Ako meranie zopakovať

Z koreňa repozitára v Bash alebo Zsh s Pythonom 3.13 v `PATH`. Filter ponechá iba tabuľku.

```sh
repo=$PWD
work=$(mktemp -d)
(
  set -o pipefail
  cd "$work" || exit 1
  env -i HOME="$work" PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" \
    python -m surebet.ingestion evidence synottip | awk '/^\|/'
)
```
