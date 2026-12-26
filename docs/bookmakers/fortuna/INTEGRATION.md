# Fortuna SK – integrácia

[Balík `fortuna`](../../../surebet/bookmakers/fortuna/) · `INFO.bookmaker=FortunaSK` · rodina `Fortuna` · [web](https://www.ifortuna.sk)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

`FortunaAdapter` spracúva PREMATCH prehľady a podľa nastavenia aj detaily. Voliteľný `FortunaLive` vytvára
samostatný in-play zdroj. Oba zachovávajú aj trhy bez určeného významu.

## Objavovanie zápasov a trhov

`surebet/fortuna/prematch.py` prechádza športy, turnaje a ich zoznamy udalostí, pre preteky má samostatnú
vetvu. `PrematchEngine` plánuje dávkové prehľady a jednotlivé detaily podľa času štartu a priority.

## Transport a protokoly

Natívny `FortunaHTTP` obsluhuje REST. Tempo obmedzuje účinná konfigurácia zdroja a `AdaptiveRate`. In-play
vetva v `surebet/fortuna/live.py` kombinuje REST snímky so správami SockJS/STOMP cez WebSocket.

## Úvodný stav a priebežné aktualizácie

`collect()` číta `views()` z bežiaceho zberača. Prvá dávka je snímka, ďalšie nesú zmeny a odstránenia.
`resync()` obnoví snímku daného zdroja. Pri zastavenom vlákne alebo pauze HTTP je PREMATCH nepoužiteľný.

## Prečo táto stratégia

Dávkový prehľad umožňuje obnoviť hlavné trhy viacerých zápasov naraz. Detail dopĺňa ďalšie trhy s vlastným
časom potvrdenia. Oba kanály fungujú v natívnom klientovi bez Chrome.

## Znovupoužité spoločné komponenty

`BatchBuilder` a `Same` obmedzujú opakované mapovanie. `PrematchFreshnessPolicy` určuje platnosť kandidátov a
`OverlapConsumer` dodáva podklady na určenie priority.

## Mapovanie na kontrakt

`mapping.fixture()` zachová ID udalosti, trhu aj výsledku. Pri hokeji `ufo:mtyp:0w-00` znamená tri výsledky v
riadnom čase, `ufo:mtyp:0w-0d` víťaza vrátane predĺženia a nájazdov. Obdobie môže určiť `syntheticGroupKey`.

## Konfigurácia, spustenie, testy

Pre už povolený lokálny zdroj bez vzdialeného presmerovania:
`BOOKMAKERS=fortuna FORTUNA_LIVE=0 python -m surebet.ingestion serve`. Export `/odds/v1` číta aj Inspector.
Offline test z dočasného adresára s `PYTHONPATH` nastaveným na koreň repozitára:
`python -m surebet.bookmakers.fortuna.tests`.

## Ladenie

V `python -m surebet.ingestion status` porovnaj `pending`, `gaps` a `Health.reasons`. `degraded` môže ponechať
časť ponuky použiteľnú, pri `paused` alebo `error` sa PREMATCH neexportuje do arbitráže.

## Známe obmedzenia

`FORTUNA_MODE=light`, iné nastavenie `FORTUNA_MARKETS` než `detail` alebo nedostupný detail obmedzia rozsah na
prehľady. Filtre športov a turnajov ďalej zužujú katalóg.
