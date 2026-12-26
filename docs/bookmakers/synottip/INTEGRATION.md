# SYNOTtip – integrácia

[Balík `synottip`](../../../surebet/bookmakers/synottip/) · `INFO.bookmaker=Synottip` · rodina `Synottip` · [web](https://sport.synottip.sk/)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

Zdroj `prematch` preberá zoznamy zápasov s trhmi a cielené detaily. `IsLive` zneplatní predzápasovú kópiu.
In-play zdroj sa neexportuje. Pri prípadnom vykonávaní stávok smie byť SYNOTtip iba druhou nohou.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/tipos.mjs` vychádza z `GetWebStandardCategories`. Pre šport načítava `GetWebStandardEvents`
s `GameIds`, `Top` a `Skip`. Cielený `GetWebStandardEventExt` dopĺňa trhy konkrétnej udalosti.

## Transport a protokoly

Zberač v Chrome posiela Gateway odpovede s dátami protobuf v poli `ReturnValue`. `cdp_source.py` rozlišuje
stránky podľa `CategoryID` a identifikátora prechodu `pass`.

## Úvodný stav a priebežné aktualizácie

Krátka stránka alebo dosiahnutie deklarovaného počtu ukončí zoznam. Odstránenie chýbajúcich zápasov vyžaduje
súvislý prechod so stabilným počtom. Deklarácia na poslednej strane musí súhlasiť s počtom rôznych zápasov
celej dávky. Filtrované stránky potvrdzujú len prítomné údaje.

## Prečo táto stratégia

Zoznam s viacerými `GameIds` pokryje veľa trhov jednou požiadavkou. Rozdiel medzi požadovanými typmi a
`AvailableGames` ukáže, kde môže byť potrebný ďalší detail.

## Znovupoužité spoločné komponenty

Dekódovanie stromu využíva `surebet.bookmakers.tipos.api`. Vlastné `mapping.py` však určuje význam podľa
športu SYNOTtipu. `BatchBuilder` a `PrematchFreshnessPolicy` sú spoločné. Scanner používa
`BaseChromeAdapter` pre Gateway aj pre explicitný export.

## Mapovanie na kontrakt

V `mapping.prematch()` je udalosť `Id`, trh `Detail.ID` a výber `TipID`. Typ vychádza z `Game.ID` a šport z
názvu v strome kategórií. Hodnoty `Rate` 0 a 1 nezakladajú ponúkaný kurz. Pri `Detail.State=3` zostáva
kladná cena v zázname, ale pozastavený trh sa do výpočtu nedostane.

## Konfigurácia, spustenie, testy

Bez `INGEST_REMOTE` pre `synottip` číta Scanner `/odds/v1` z `CDP_GATEWAY_URL`. Pri explicitnom exporte
použije register `REMOTE_ADAPTER` a Runner prázdnu adresu odmietne. Zber vyžaduje
samostatný automat v Chrome a Gateway; `serve` ich nespustí. Offline test z dočasného adresára s `PYTHONPATH`
nastaveným na koreň repozitára: `python -m surebet.bookmakers.synottip.tests`.

## Ladenie

V `CaptureSource.status()` porovnaj `requested_games`, `available_games` a `held_markets`. Ak chýbajú zápasy,
`Coverage.gaps` odlíši chýbajúcu stránku od zmeny počtu počas prechodu.

## Známe obmedzenia

Úplnosť prechodu športom a úplnosť trhov zápasu sa vyhodnocujú oddelene. Aj po úspešnom prechode môže byť
`DetailCount` vyšší než počet doručených trhov.
