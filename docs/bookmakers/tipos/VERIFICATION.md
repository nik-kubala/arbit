# TIPOS – správa o overení integrácie

26. 12. 2026 · [`tipos`](../../../surebet/bookmakers/tipos/) · `surebet-odds/1` · základ porovnania `134a84e6`

## Rozsah a vstupy

Všetkých 15 verziovaných vstupov: katalóg, sondy, osem strán PREMATCH, detail, tri in-play zoznamy
a záznam SignalR. `tests.recorded()` mapuje 13 vstupov so zápasmi; katalóg a sondy slúžia na objavovanie.
V zázname SignalR je 41 prijatých rámcov a 18 zmien detailu, z toho 16 pred odhlásením jedného zápasu.

## Spôsob objavovania

Zdroje a poradie prechodov vyplývajú z `api.py`, `adapter.py` a `signalr.py`. Kontrola čítala lokálne vstupy
bez kontaktu s TIPOS.

## Spustené overenia

Python 3.11, 3.13 a 3.15, izolované dočasné adresáre, `PYTHONPATH` nastavený na koreň repozitára:

- `python -m surebet.bookmakers.tipos.tests`: 63 testov, kód 0. `test_http_base_*` overujú oddelené
  potvrdenia, odkazy, zámok, resync jedného prúdu a vypnutie in-play.
- `python -m surebet.ingestion.tests`: 72 scenárov vrátane registra a referenčného prehratia, kód 0.
  `python -m surebet.ingestion.tests_shared_contracts`: 11 scenárov, kód 0.
- Jednorazové porovnanie s `134a84e6` pri rovnakých hodinách a deterministických epochách: bajtová zhoda
  mapovania, stavov, dávok aj exportu z `OddsStore` na všetkých troch verziách. Adaptér vytvoril 86 dávok
  PREMATCH a 67 in-play vrátane potvrdení, odstránení, výpadkov a obnovy. Poradie výberov aj časy zostali zachované.
- Python 3.13: `python -m surebet.ingestion evidence tipos` zodpovedá všetkým 13 riadkom
  [tabuľky výsledkov](COVERAGE.md), kód 0.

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

Python 3.13: `check_integration.py --all --root "$PYTHONPATH" --inspector "$PYTHONPATH"`:
**10/10 balíkov, kód 0**, vrátane kontraktu a lokálneho Inspectora E2E pre Tipos. Test rozdelil
PREMATCH a in-play podľa `Fixture.live`.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `Tipos`, rodina `Tipos`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Počet trhov v in-play zozname sa môže líšiť od novšieho detailu. Treba ich porovnať pri rovnakom čase
pozorovania a nezamieňať úspešné pripojenie s prijatím ceny.

## Obmedzenia a zostávajúca práca

Testy výpadku zberu a nekompatibilných trhov používajú lokálne dáta. Reálnu čerstvosť ani dostupnosť
zdroja nepotvrdzujú. Kontrolu integrácie možno zopakovať z dočasného adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" tipos --root "$PYTHONPATH"
```
