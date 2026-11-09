# Sedem dní pre Fortunu a PulseScore

Vetva `codex/horizont-7-dni` nadväzuje na voliteľné pripojenie Fortuna(SK) z PulseScore.
Vlastná Fortuna ostáva predvoleným zdrojom; PulseScore Fortuna sa sama nezapína.
Na main ani na server táto vetva zatiaľ nasadená nie je.

## Rozsah a tempo

- Predvolený serverový `MAX_HOURS_AHEAD` je 168 hodín. Existujúca hodnota v `.env` má prednosť:
  pri aktivácii je potrebné v paneli nastaviť 168, inak server ponechá svoj pôvodný filter (napr. 32 h).
- Vlastný Chrome zber Fortuny (rozšírenie 1.15.0) načíta zoznam zápasov do 168 h. Hlavné kurzy do 32 h
  obnovuje ako doteraz; vzdialený prehľad každých 300 s. Vzdialené futbalové/hokejové/volejbalové detaily
  spracúva po najviac 20 za kolo, najstaršie prvé, jednotlivý detail najskôr po 300 s.
  Zápasy zo zoznamu hot ostávajú prednostné podľa existujúcich pravidiel.
- PulseScore Tipsport a dodatočné stávkovky používajú maximálny horizont 168 h. Prvé kolo načíta celý
  horizont; potom sa opakujú blízke strany a celé kolo najskôr po 300 s od dokončenia posledného úspešného.
  `TIPSPORT_NEAR_HOURS` ostáva existujúce nastavenie pre Tipsport; `PULSESCORE_NEAR_HOURS` (32) pre ostatné.
  `PULSESCORE_FAR_INTERVAL_SEC` (300, minimum 30 s) nahrádza pri tomto zapojení pôvodné počítanie kôl.
- Po neúspešnom plnom kole alebo dosiahnutí limitu strán sa zachová cache a nový plný pokus sa odloží
  aspoň o 60 s, aby sa mohli obnovovať blízke zápasy. Začaté zápasy a dáta za horizontom z cache vypadnú.
- Vzdialené zápasy zostávajú v pamäti medzi blízkymi kolami. Čas kurzu sa neprepisuje na aktuálny čas:
  starý kurz z PulseScore sa rozšírením horizontu nestáva čerstvým. Ochrany proti starým kurzom ostávajú.
- Limity požiadaviek a nastavenia LIVE sa nemenia. Rozšírenie Niké a DOXXbetu má pôvodný rozsah ponuky.
  Serverový spoločný filter sa zmení aj pre ostatné zdroje vrátane Bet365, ktorých adaptér ho používa.

Viac zápasov znamená viac práce pri prvom plnom kole a pri vzdialených dávkach. Priorita blízkych dát
a malé dávky obmedzujú dopad, nie sú zárukou nulového spomalenia. Reálne pokrytie závisí aj od ponuky
zdroja, limitov počtu strán a času potrebného na dokončenie kola. PulseScore vlastný interval obnovy
na strane poskytovateľa (v meraní až ~29 min pri vzdialených zápasoch) toto nastavenie nezmení.

## Aktivácia po schválení main

1. Po výslovnom pokyne používateľa zlúčiť a nasadiť vetvu bežným postupom.
2. V paneli nastaviť `MAX_HOURS_AHEAD=168`. Nové nastavenia majú predvolené hodnoty
   `PULSESCORE_NEAR_HOURS=32`, `PULSESCORE_FAR_INTERVAL_SEC=300`; ostatné položky a kľúče zachovať.
3. Použiť rozšírenie 1.15.0 a obnoviť kartu Fortuny. Ostatné karty netreba meniť kvôli samotnému horizontu.
4. Overiť zápasy za 3–7 dní a porovnať čerstvosť blízkej ponuky s pôvodným stavom.

Návrat: obnoviť pôvodnú verziu rozšírenia a predchádzajúci `MAX_HOURS_AHEAD` v paneli. Kľúče sa nemenia.

## Overenie pred nasadením

- `python -m unittest surebet.test_horizon surebet.test_fortuna_pulsescore`
- `python -m surebet.tests`
- `python -m surebet.main --demo --once`
- `node extension/test-horizon.mjs`

Regresie kontrolujú hranice 72/168/169 h, zachovanie vzdialených dát medzi blízkymi kolami, časovanie 300 s,
neúspešné a neúplné kolá, vyradenie začatých zápasov, zapojenie továrne providerov, poradie Fortuny
a limit 20 vzdialených detailov. Testy nevolajú stávkovky. Živý prevádzkový test sedemdňového zberu ešte neprebehol.
