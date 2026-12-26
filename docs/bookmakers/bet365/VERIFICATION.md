# Bet365 – správa o overení integrácie

26. 12. 2026 · [`bet365`](../../../surebet/bookmakers/bet365/) · `surebet-odds/1` · `906539cd`

## Rozsah a vstupy

Offline rozsah tvorí preklad snímok a správ Bet365 na kontrakt. `tests.recorded()` volá `map_snapshot()`
priamo a pre WebSocket prehráva `ZapStream`.

## Spôsob objavovania

Kód `receiver.py` a `hub_source.py` dokladá pasívne spracovanie otvorených pohľadov. Pri overení sa nespúšťal
Chrome ani vyhľadávanie zápasov na webe.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence bet365`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- Východiskový beh `check_integration.py bet365 --root "$PYTHONPATH"`: kód 1, chýbali všetky tri dokumenty. Kontrakt aj Inspector E2E prešli.
- Pri obnove dokumentácie sa Inspector neopakoval. Testy balíka, celá sada a izolované demo sa nespúšťali.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | `adapter.build()` vyžaduje vzdialený export. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Rozšírenie s prijímačom nebežalo proti webu. |
| Offline implementačná správnosť | OVERENÉ | Preklad HTTP a tém WebSocket, kontrakt a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Chýba meranie párovania výberov s témami `PM` v čase. |
| Reálny LIVE zber | NEOVERENÉ | Prehraté rámce nedokazujú aktívny odber in-play. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Porovnať čas novej ceny s časom potvrdenia po strate a obnove spojenia. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py bet365`: **OK (kontrakt + Inspector E2E)**. Vstupy zahŕňali PREMATCH
aj in-play. Test ich rozdelil podľa `Fixture.live`.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `Bet365`, rodina `Bet365`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Úspešný export z `evidence` nezaručuje použiteľnosť zdroja `observed`. Pri overovaní prijímača treba odlíšiť
aktualizáciu ceny od správy o stave spojenia.

## Obmedzenia a zostávajúca práca

Overiť odmietnutie nepotvrdených cien v `tests_hub.py` a neštandardných ponúk v `tests.py`. Kontrolu
integrácie možno zopakovať z dočasného adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" bet365 --root "$PYTHONPATH"
```
