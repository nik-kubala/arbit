# Tipsport SK – správa o overení integrácie

26. 12. 2026 · [`tipsport`](../../../surebet/bookmakers/tipsport/) · `surebet-odds/1` · `906539cd`

## Rozsah a vstupy

Meranie používa `PrematchFeed` a prehratie in-play dát v prijímači rozšírenia. `HubSource` prekladá oba stavy
na kontrakt. Samostatná vetva PREMATCH cez Gateway má vlastné testy.

## Spôsob objavovania

Vstupy spracoval lokálny prijímač v testovacom režime. Automatické stránkovanie a zlučovanie buniek v
`prematch-cdp` sú opísané podľa kódu; Chrome ani skutočný web sa nepoužili.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence tipsport`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- Východiskový beh `check_integration.py tipsport --root "$PYTHONPATH"`: kód 1, chýbali všetky tri dokumenty. Kontrakt aj Inspector E2E prešli.
- Pri obnove dokumentácie sa Inspector neopakoval. Testy balíka, celá sada a izolované demo sa nespúšťali.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | `build()` číta vzdialený export. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Zberač CDP ani rozšírenie nebežali na webe. |
| Offline implementačná správnosť | OVERENÉ | Cesta cez `HubSource`, kontrakt a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Vstupy nepreverili automatické prechody `prematch-cdp`. |
| Reálny LIVE zber | NEOVERENÉ | Lokálne prehratie zmien prijímača. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Porovnať čas začiatku požiadavky a čas prijatia tej istej bunky pri súbehu pohľadu s detailom. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py tipsport`: **OK (kontrakt + Inspector E2E)**. Vstupy zahŕňali
PREMATCH aj in-play. Test ich rozdelil podľa `Fixture.live`.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `TipsportSK`, rodina `Tipsport`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Dostupnosť všetkých pohľadov z katalógu treba doložiť osobitne. Pri zmene štruktúry treba porovnať ID trhov a
výberov medzi zoznamom a detailom a skontrolovať fázu zápasu.

## Obmedzenia a zostávajúca práca

Pre Gateway skontrolovať
`tests_cdp_source.py::test_late_detail_started_before_newer_view_preserves_view_cells`, pre prijímač
`tests.py::test_valid_arbitrage_and_false_positives`. Kontrolu integrácie možno zopakovať z dočasného
adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" tipsport --root "$PYTHONPATH"
```
