# Fortuna SK – správa o overení integrácie

26. 12. 2026 · [`fortuna`](../../../surebet/bookmakers/fortuna/) · `surebet-odds/1` · `906539cd`

## Rozsah a vstupy

Overenie zahŕňa `tests.recorded_captures()`, preklad REST odpovedí a konečné stavy po prehratí WebSocket dát.
Niektoré vstupy poskytujú iba trhy bez celej štruktúry udalosti.

## Spôsob objavovania

Cestu od športu cez turnaj po detail opisuje `PrematchEngine`, spracovanie odberov `LiveSync`. Pri offline
kontrole sa neotváralo spojenie s Fortunou.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence fortuna`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- Východiskový beh `check_integration.py fortuna --root "$PYTHONPATH"`: kód 1, chýbali všetky tri dokumenty. Kontrakt aj Inspector E2E prešli.
- Po obnove `check_integration.py --all`: kód 0 vrátane Inspectora E2E, 15 riadkov dôkazov pre Fortunu.
- `surebet.ingestion.tests_adapter_parity` na 3.11, 3.13 a 3.15: prechod na `BaseHttpAdapter`
  zachoval oproti `906539cd` všetky polia 80 zápasov, 2 486 trhov, 4 980 výberov a 30 dávok PREMATCH.
  Hodiny sú pevné, epocha producenta nahradená konštantou, zápasy a trhy zoradené podľa ID.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEOVERENÉ | Natívny klient je implementovaný, sieťový beh chýba. |
| Browser-dependent prevádzková pripravenosť | NEPOUŽITÉ | `FortunaAdapter` používa vlastný HTTP klient. |
| Offline implementačná správnosť | OVERENÉ | Mapovanie prehľadov, detailov a prehratých správ, kontrakt a Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Chýba meranie celého prechodu a oneskorenia detailov. |
| Reálny LIVE zber | NEOVERENÉ | Prehratie správ neoverilo dostupnosť odberov. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Porovnať čas jednotlivých trhov po striedaní prehľadu a detailu. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py fortuna`: **OK (kontrakt + Inspector E2E)**. Vstupy zahŕňali
PREMATCH aj in-play. Test ich rozdelil podľa `Fixture.live`.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `FortunaSK`, rodina `Fortuna`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Zhodu pravidiel pri menej bežných typoch treba doložiť aj mimo vzorky. V prevádzke by bolo potrebné porovnať
známe zápasy s počtami v každej vetve katalógu.

## Obmedzenia a zostávajúca práca

Pri zmenách overiť prechod do nepoužiteľného stavu v
`test_prematch_unusable_when_thread_dies_or_http_is_blocked` a porovnanie kurzov v
`tests.py::test_scanner_integration`. Kontrolu integrácie možno zopakovať z dočasného adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" fortuna --root "$PYTHONPATH"
```
