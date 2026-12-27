# Stake – integrácia

[Balík `stake`](../../../surebet/bookmakers/stake/) · `INFO.bookmaker=Stake` · rodina `Stake` · [web](https://stake.com/)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

`cdp_source.CaptureSource` prijíma predzápasové udalosti a kurzy z turnajov. Rozlišuje ľahký zoznam bez cien,
plné stránky kurzov a vyžiadaný detail. Pre Stake je podávanie stávok za reálne peniaze trvalo zakázané.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/stake.mjs` dopĺňa známe športy o e-športy zo `sportList`. V kategóriách nájde turnaje, ich
`fixtureList` číta po stránkach a detail známej udalosti získava cez `slugFixture`.

## Transport a protokoly

Zberač vykonáva verejné dotazy GraphQL cez POST v Chrome a posiela dáta v pôvodnej štruktúre do Gateway.
Označenie `native=true` opisuje formát odpovede; požiadavku vykonáva prehliadač.

## Úvodný stav a priebežné aktualizácie

Hlavička udalosti nepotvrdzuje ceny. Stránka alebo detail potvrdia len prítomné trhy. Pri oneskorenom doručení
rozhoduje `started_at`, pri jeho absencii `captured_at`. Chýbajúci zápas možno vyradiť až po úplnom prechode
turnajom.

## Prečo táto stratégia

Zoznam bez kurzov udržiava katalóg a plné stránky dodávajú ceny. Cielený detail umožňuje znovu pozorovať
konkrétny zápas bez prechodu celého turnaja. `adapter.py` neobsahuje samostatného sieťového klienta.

## Znovupoužité spoločné komponenty

Gateway odovzdáva údaje do `CaptureSource`. Dávky skladá `BatchBuilder`, platnosť určuje
`PrematchFreshnessPolicy` a Scanner používa spoločný `BaseChromeAdapter` pre Gateway aj pre explicitný export.

## Mapovanie na kontrakt

Identitou zápasu je `id`; `slug` sa môže pri zmene štartu zmeniť. `mapping.market_key()` kombinuje
špecifikátory s `extId` trhu alebo náhradným ID šablóny. Výber má vlastné `extId` alebo názov.

## Konfigurácia, spustenie, testy

Bez `INGEST_REMOTE` pre `stake` číta Scanner `/odds/v1` z `CDP_GATEWAY_URL`. Pri explicitnom exporte
použije register `REMOTE_ADAPTER` a Runner prázdnu adresu odmietne. Zber vyžaduje
samostatný automat v Chrome a Gateway; `serve` ich nespustí. Offline test z dočasného adresára s `PYTHONPATH`
nastaveným na koreň repozitára: `python -m surebet.bookmakers.stake.tests`.

Kooperácia je predvolene vypnutá. Pri vzniku `CaptureSource` overí `bookmaker_config`
absolútnu cestu v `SUREBET_COOP_SOCKET`. Bez nej sa časové dôkazy kooperácie neprijmú.
Samotná konfigurácia cesty neudeľuje povolenie na zber.

## Ladenie

Pri `Health.state=syncing` hľadaj otvorený trh s čerstvou cenou. `Coverage.pending` počíta zápasy bez
čerstvého trhu aj po aktualizácii ich hlavičiek. Pri duplicite skontroluj natívne ID a `identity_conflict`.

## Známe obmedzenia

Limity dotazu môžu skrátiť skupiny trhov. `tests.recorded()` používa syntetický vstup. Skutočnú ponuku ani
pravidlá vyhodnotenia Stake tento vstup nedokladá.
