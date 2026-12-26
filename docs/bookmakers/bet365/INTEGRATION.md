# Bet365 – integrácia

[Balík `bet365`](../../../surebet/bookmakers/bet365/) · `INFO.bookmaker=Bet365` · rodina `Bet365` · [web](https://www.bet365.com)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

Experimentálny prijímač v `receiver.py` preberá verejné pohľady z otvorených kariet Chrome. `hub_source.py`
vedie pre každý pohľad samostatné zdroje `observed`, `prematch` a `live`.

## Objavovanie zápasov a trhov

`mapping.map_snapshot()` hľadá udalosti v riadkoch `EV`, dvojiciach účastníkov `PA` a skupinách `MG`. Rozsah
určuje navigácia používateľa. Prijímač sám neprechádza katalóg líg.

## Transport a protokoly

Rozšírenie odovzdáva snímky HTTP a rámce WebSocket cez `bet365-capture/1`. `zap.ZapStream` sleduje snímky a
zmeny podľa spojenia a témy. Pasívny príjem nemá vlastný plán HTTP požiadaviek.

## Úvodný stav a priebežné aktualizácie

`HubSource._rebuild()` páruje výber so správou `PM` podľa `FI` a `ID`. Cena z HTTP bez potvrdenia patrí len do
`observed` s `usable=False`. Po strate spojenia vyžaduje nové potvrdenie z novej snímky.

## Prečo táto stratégia

HTTP poskytuje kontext trhu, no jeho vek nie je spoľahlivo známy. WebSocket umožňuje viazať cenu na konkrétny
výber. `adapter.build()` ponúka iba vzdialené čítanie; samostatný natívny zberač tu chýba.

## Znovupoužité spoločné komponenty

`HubSource` skladá dávky cez `BatchBuilder`, `HubExport` používa `OddsStore` a `wire.respond`.
Scanner ich číta cez `RemoteAdapter`; výklad tém `PM` a `InPlay` zostáva v balíku Bet365.

## Mapovanie na kontrakt

Pri väzbe na zápas rozhodujú `FI` a `OI` podľa tvaru tabuľky. `mapping.py` skladá ID trhu z typu a poradia;
výber nesie `ID` alebo `BI`. Futbalovému typu `40` priradí výsledok 1/X/2 v riadnom čase pri zhode rolí.

## Konfigurácia, spustenie, testy

`adapter.py` vyžaduje pre `bet365` výslovný záznam v `INGEST_REMOTE` smerujúci na export `/odds/v1` prijímača.
Samotné `BOOKMAKERS=bet365` na zber nestačí. Offline test z dočasného adresára s `PYTHONPATH` nastaveným na
koreň repozitára: `python -m surebet.bookmakers.bet365.tests`.

## Ladenie

V `HubSource.collect()` odlíš `unconfirmed_http`, `capture_silence` a `expired`. `pending.without_native_pm`
počíta pozorované zápasy bez zodpovedajúceho zápasu v zdroji PREMATCH.

## Známe obmedzenia

Priame mapovanie snímky v `tests.recorded()` nepreverí podmienky prijímača. Ani telemetria DOM v
`surebet/cdp_gateway/gateway.py` neposkytuje export kurzov Bet365.
