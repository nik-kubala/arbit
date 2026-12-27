# Niké – správa o overení integrácie

26. 12. 2026 · [`nike`](../../../surebet/bookmakers/nike/) · `surebet-odds/1` · `906539cd`

## Rozsah a vstupy

Overený bol priechod zoznamov a detailov Niké cez `CaptureSource` do jednej dávky PREMATCH vrátane mapovania
mriežky tipov. Počty sú výsledkom zlúčenia.

## Spôsob objavovania

Vstupy sa prehrali s pevnými hodinami podľa `tests.recorded()`. Kroky vyhľadávania v NikeOne vychádzajú zo
zdrojového kódu; prehliadač sa nespúšťal.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence nike`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- Východiskový beh `check_integration.py nike --root "$PYTHONPATH"`: kód 1, chýbali všetky tri dokumenty. Kontrakt aj Inspector E2E prešli.
- Po obnove `check_integration.py --all`: kód 0 vrátane Inspectora E2E, 1 riadok dôkazov pre Niké.
- `surebet.ingestion.tests_adapter_parity` na 3.11, 3.13 a 3.15: prechod na `BaseChromeAdapter`
  zachoval oproti `906539cd` všetky polia 4 zápasov, 178 trhov, 575 výberov a 3 dávok PREMATCH.
  Lokálny export má pevné hodiny, epocha producenta je konštantná, zápasy a trhy zoradené podľa ID.

### Obmedzenie sólo stávky – syntetická kontrola

Na strome `2c00448b` (`12e18ad2` + `33a7b306`) prešlo 19 cielených testov a 22 kontrol katalógu
a spracovania odpovedí. Pri zmene samotného `min_multiple` pred kontrolnou snímkou odmietol Scanner
starý tip a `Lane.apply` v Inspectore zaznamenal `blocked:native_combo_only`. Po novšom úplnom
detaile s `1` a synchrónnej revalidácii `fresh_enough` sa obnovilo `publication_verified`.
Zmena doručená až po snímke sa prejavila pri ďalšom `ArbSearch.state()`.

Pri opätovnom použití `betId` medzi typmi `122` a `361` nový regresný test na tomto strome zlyhal.
Po oddelení tipov podľa definície prešlo 20/20 cielených testov. V deväťkrokovom prehratí cez obe
čítačky zostali po zákaze len na dvojtipe dva kurzy typu `122`; po zákaze aj na `122` nezostal žiadny.
Išlo o prenos v pamäti bez externého zberu, používateľského rozhrania a odoslania.

Na `943d98fd` po vynechaní trhu zlyhalo 36 zo 73 syntetických prípadov a 3 zo 16 krokov
publikácie. Po oprave samostatne aj v spojení s `12e18ad2` prešlo 25/25 cielených testov,
73/73 prípadov a 16/16 krokov. V štyroch ďalších prípadoch ostal výpočet rozpracovaný
cez celý výpadok: Scanner ho zamietol a `Lane.apply` vrátil `blocked:native_combo_only`.
Po vymazaní celého zápasu pri TTL 120 s nový detail bez pravidla opäť vydal dva kurzy.
Zákaz prijatý až medzi `_check` a `apply` stále umožnil dočasné `publication_verified`;
nasledujúce čítanie stavu príležitosť zneplatnilo. Doručenie mimo procesu sa netestovalo.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | `build()` nezapája priame načítanie z `prematch.py`. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Automat v Chrome a otáčanie menu sa netestovali. |
| Offline implementačná správnosť | OVERENÉ | Zlúčenie vstupov PREMATCH, kontrakt a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Nemerala sa rotácia katalógu ani čakanie na detail. |
| Reálny LIVE zber | NEPOUŽITÉ | Balík deklaruje `INFO.live=False`; in-play nie je súčasťou zberu. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Overiť zmenu času štartu, výpadok menu a následné potvrdenie rovnakého trhu. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py nike`: **OK (kontrakt + Inspector E2E)**. Overený bol PREMATCH;
in-play zdroj balík nedeklaruje.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `NikeSK`, rodina `Nike`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Ak sa zmení štruktúra `selectionGrid`, treba znovu porovnať roly a stav tipov s pravidlami. Frekvenciu
obnovenia možno zistiť až z postupnosti potvrdení konkrétneho výberu.

## Obmedzenia a zostávajúca práca

Pri zmene mapovania overiť odlíšenie periód a jednotiek v
`test_extra_sports_negative_scope_and_units_do_not_cross` a obnovu v
`tests.py::test_freshness_stale_and_resync`. Kontrolu integrácie možno zopakovať z dočasného adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" nike --root "$PYTHONPATH"
```
