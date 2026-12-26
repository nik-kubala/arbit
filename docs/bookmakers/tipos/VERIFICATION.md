# TIPOS – správa o overení integrácie

26. 12. 2026 · [`tipos`](../../../surebet/bookmakers/tipos/) · `surebet-odds/1` · `906539cd`

## Rozsah a vstupy

Vstupy PREMATCH používajú strom `EventTree`, in-play používa zoznam a snímky detailov SignalR.
`tests.recorded()` pre každý typ volá príslušné mapovanie z `mapping.py`.

## Spôsob objavovania

Zdroje a poradie prechodov vyplývajú z `api.py`, `adapter.py` a `signalr.py`. Kontrola čítala lokálne vstupy
bez kontaktu s TIPOS.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence tipos`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- Východiskový beh `check_integration.py tipos --root "$PYTHONPATH"`: kód 1, chýbali všetky tri dokumenty. Kontrakt aj Inspector E2E prešli.
- Pri obnove dokumentácie sa Inspector neopakoval. Testy balíka, celá sada a izolované demo sa nespúšťali.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEOVERENÉ | Implementáciu HTTP a SignalR sme neoverovali na webe. |
| Browser-dependent prevádzková pripravenosť | NEPOUŽITÉ | `TiposAdapter` obsluhuje natívny klient. |
| Offline implementačná správnosť | OVERENÉ | Mapovanie oboch režimov, kontrakt a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Nemeral sa priebeh stránkovania celého katalógu. |
| Reálny LIVE zber | NEOVERENÉ | Nebežal odber skutočných zmien detailov. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Zmerať oneskorenie strán a skontrolovať obnovu po prerušení prúdu zmien. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py tipos`: **OK (kontrakt + Inspector E2E)**. Vstupy zahŕňali PREMATCH
aj in-play. Test ich rozdelil podľa `Fixture.live`.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `Tipos`, rodina `Tipos`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Počet trhov v in-play zozname sa môže líšiť od novšieho detailu. Treba ich porovnať pri rovnakom čase
pozorovania a nezamieňať úspešné pripojenie s prijatím ceny.

## Obmedzenia a zostávajúca práca

V `tests.py` preveriť výpadok zberu cez `test_all_failed_pass_stays_stale_until_next_completes` a porovnanie
trhov cez `test_valid_arbitrage_and_false_positives`. Kontrolu integrácie možno zopakovať z dočasného
adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" tipos --root "$PYTHONPATH"
```
