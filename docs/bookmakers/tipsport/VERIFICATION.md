# Tipsport SK – správa o overení integrácie

27. 12. 2026 · [`tipsport`](../../../surebet/bookmakers/tipsport/) · `surebet-odds/1`

## Rozsah a vstupy

Meranie používa `PrematchFeed` a prehratie in-play dát v prijímači rozšírenia. `HubSource` prekladá oba stavy
na kontrakt. Samostatná vetva PREMATCH cez Gateway má vlastné testy.

## Spôsob objavovania

Vstupy spracoval lokálny prijímač v testovacom režime. Automatické stránkovanie a zlučovanie buniek v
`prematch-cdp` sú opísané podľa kódu; Chrome ani skutočný web sa nepoužili.

## Spustené overenia

Izolovaný adresár, `PYTHONPATH` nastavený na koreň repozitára, bez prístupu na web stávkovky.

- `python -m surebet.bookmakers.tipsport.tests` na Pythone 3.13: `TipsportSK adaptér: OK – 22 testov`, rc 0.
  `from_config(INFO)` pri chýbajúcom kľúči použije prijímač, prijme jednu aj viac adries
  a odmietne explicitný export bez adresy alebo s nesprávnym typom.
  Vypnutý zdroj odmietne Runner aj s explicitným exportom.
- Oproti `aadd8eda` sa zhoduje všetkých 884 821 B z 9 záznamov (294 zápasov, z toho 126 PREMATCH)
  aj 121 776 B zo 6 dávok `prematch-cdp`. Oba čítače dostali ten istý lokálny export: snímku,
  prázdnu deltu a snímku po resyncu. Test porovnáva `contract.iter_json` s pevnou epochou a hodinami.
- `python -m surebet.ingestion evidence tipsport`: rc 0, [9 riadkov](COVERAGE.md).
- `check_integration.py --all` s opravou Stake z #53: `TOTAL 10/10 passed`, rc 0 vrátane Inspector E2E.
  Pred #53 prešiel Tipsport tiež, celkový výsledok bol 9/10 (rc 1 iba pre Stake).

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | `build()` číta vzdialený export. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Zberač CDP ani rozšírenie nebežali na webe. |
| Offline implementačná správnosť | OVERENÉ | `HubSource`, detail z `CaptureSource` cez `BaseChromeAdapter`, kontrakt a lokálny Inspector. |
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
