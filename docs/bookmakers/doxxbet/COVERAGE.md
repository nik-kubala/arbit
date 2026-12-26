# DOXXbet – pokrytie

26. 12. 2026 · offline · [`tests.recorded()`](../../../surebet/bookmakers/doxxbet/tests.py) · `906539cd`

## Zhrnutie

`tests.recorded()` spracuje prehľad PREMATCH s názvami z menu. Tabuľka ukazuje rozsah tejto odpovede a podiel
klasifikovaných trhov. Detailové požiadavky plánovača sa tu nevykonávajú.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| offers-prematch | 1212 (0) | 24 | 246 | 1313 | 19 | 5260 (5090) | 560 (5) | 365 / 554 / 1403 |

## Dôkazy úplnosti

PREMATCH: NEOVERENÉ. `declared.fixtures` vychádza z pozorovaných zoznamov, prípadne z uložených zápasov.
Nezávislý počet všetkých udalostí a trhov chýba.

## Dostupné verzus zbierané

Zberač obmedzuje zoznam dátumom a detaily radí podľa plánu. Skrátená odpoveď môže stratiť údaje potrebné na
klasifikáciu. `cdp_source.GAPS` uvádza tieto medzery aj pri stave `ok`.

## PREMATCH a LIVE

PREMATCH: `GetOfferList` a cielený `GetOfferEventDetail`; dôkaz v tabuľke sa týka prehľadu. In-play zdroj nie
je podporovaný (`INFO.live=False`).

## Čerstvosť a obnova

`cdp_source.py` nastavuje `max_age=600` s a `Health.ttl=30` s. Ide o limity platnosti ceny a ticha zdroja.
Oneskorený vstup pokrýva `tests.py::test_cdp_stale_capture_does_not_overwrite_newer`.

## Sémantika trhov

V hokeji je `uf:1` s tromi výsledkami v riadnom čase odlišný od `uf:406` s dvomi výsledkami vrátane predĺženia
a nájazdov. Druhý vyžaduje aj presnú vysvetlivku. Futbalové `uf:1` ostáva bez tohto dôkazu.

## Neznáme, medzery a nepodporované

Zmerať treba, koľko udalostí z jednotlivých dní získa detail pred expiráciou a koľkým trhom chýba vysvetlivka
k vyhodnoteniu.

## Ako meranie zopakovať

Z koreňa repozitára v Bash alebo Zsh s Pythonom 3.13 v `PATH`. Filter ponechá iba tabuľku.

```sh
repo=$PWD
work=$(mktemp -d)
(
  set -o pipefail
  cd "$work" || exit 1
  env -i HOME="$work" PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" \
    python -m surebet.ingestion evidence doxxbet | awk '/^\|/'
)
```
