# DOXXbet – správa o overení integrácie

26. 12. 2026 · [`doxxbet`](../../../surebet/bookmakers/doxxbet/) · `surebet-odds/1` · `906539cd`

## Rozsah a vstupy

Vstupom bol prehľad PREMATCH a menu spracované funkciou `mapping.overview()`. Offline počty sa vzťahujú iba na
riadky po odfiltrovaní in-play.

## Spôsob objavovania

Postup získania zoznamov podľa dátumu a detailov podľa ID vychádza z `doxx.mjs` a `cdp_source.py`. Pri meraní
sa na DOXXbet neposielali požiadavky.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence doxxbet`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- Východiskový beh `check_integration.py doxxbet --root "$PYTHONPATH"`: kód 1, chýbali všetky tri dokumenty. Kontrakt aj Inspector E2E prešli.
- Pri obnove dokumentácie sa Inspector neopakoval. Testy balíka, celá sada a izolované demo sa nespúšťali.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | Adaptér je čitateľ exportu Gateway. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Plánovanie a načítanie stránok v Chrome nebežalo. |
| Offline implementačná správnosť | OVERENÉ | Mapovanie prehľadu, prenos kontraktu a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Rozsah dátumov ani dostupnosť detailov sa nemerali. |
| Reálny LIVE zber | NEPOUŽITÉ | Balík deklaruje `INFO.live=False`; in-play nie je súčasťou zberu. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Porovnať prehľad a detail toho istého trhu vrátane času a stavu dvojtipu. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py doxxbet`: **OK (kontrakt + Inspector E2E)**. Overený bol PREMATCH;
in-play zdroj balík nedeklaruje.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `DOXXbet`, rodina `Doxxbet`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Pri futbalovom `uf:1` treba doložiť čas vyhodnotenia pravidlami kancelárie. Samotná prítomnosť remízy
nepreukazuje, či sa počíta predĺženie.

## Obmedzenia a zostávajúca práca

Pri kontrole falošných zhôd použiť `tests.py::test_valid_arbitrage_and_false_lookalikes`; obnovu dvojtipu
kontroluje `test_cdp_open_list_cannot_reopen_unconfirmed_double`. Kontrolu integrácie možno zopakovať z
dočasného adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" doxxbet --root "$PYTHONPATH"
```
