# Stake – pokrytie

26. 12. 2026 · offline · [`tests.recorded()`](../../../surebet/bookmakers/stake/tests.py) · `906539cd`

## Zhrnutie

Meranie je výhradne syntetické. `tests.recorded()` prehráva pripravené vstupy cez `CaptureSource` a meria
výslednú dávku. Počty opisujú správanie kódu na tejto vzorke a neposkytujú odhad rozsahu webu.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch.json (zberač stake.mjs native=true, syntetické) | 7 (0) | 4 | 5 | 28 | 22 | 64 (61) | 25 (21) | 6 / 24 / 54 |

## Dôkazy úplnosti

Pri stránkovaní vyžaduje `_page()` súvislé stránky, krátku poslednú stranu a zhodu unikátnych zápasov s
`fixtureCount`. Aj pri zhode v turnaji zostáva `Coverage.complete=False` pre celý zdroj.

## Dostupné verzus zbierané

Objavovanie vychádza zo známych športov a e-športov. Plný dotaz v `stake.mjs` obmedzuje šablóny na 150 v
skupine a trhy na 40 v šablóne. Chýbajúca stránka blokuje vyraďovanie zápasov z turnaja.

## PREMATCH a LIVE

PREMATCH: prehliadač má načítať plné stránky `fixtureList` a vybrané detaily. Online priebeh je NEOVERENÝ.
In-play zdroj nie je podporovaný (`INFO.live=False`).

## Čerstvosť a obnova

Základ `max_age` v režime `legacy` je 120 s; `unified_300s` používa spoločný limit kandidátov. Detail ani
hlavička neposunú čas nevráteného trhu. Scenár: `tests.py::test_per_market_confirmed_at_and_header_isolation`.

## Sémantika trhov

`mapping.RULES` vychádza z významu šablón v staršom poskytovateľovi, napríklad futbal `1` pre výsledok a `18`
pre súčet gólov. Pri súčtoch chýba dôkaz pre celé a štvrťové čiary. Pravidlá Stake zostávajú NEOVERENÉ.

## Neznáme, medzery a nepodporované

Chýba nezávislý súpis dostupných športov a trhov aj porovnanie s reálnym formátom odpovedí. Overiť treba najmä
zhodu identít medzi turnajovou stránkou a detailom.

## Ako meranie zopakovať

Z koreňa repozitára v Bash alebo Zsh s Pythonom 3.13 v `PATH`. Filter ponechá iba tabuľku.

```sh
repo=$PWD
work=$(mktemp -d)
(
  set -o pipefail
  cd "$work" || exit 1
  env -i HOME="$work" PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" \
    python -m surebet.ingestion evidence stake | awk '/^\|/'
)
```
