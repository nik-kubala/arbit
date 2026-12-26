# DOXXbet – integrácia

[Balík `doxxbet`](../../../surebet/bookmakers/doxxbet/) · `INFO.bookmaker=DOXXbet` · rodina `Doxxbet` · [web](https://www.doxxbet.sk/)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

`cdp_source.CaptureSource` prijíma prehľady a detaily PREMATCH. `GetWholeMenu` môže doplniť názvy športov a
súťaží. Riadky označené `LiveBetting=Y` sa do tohto zdroja nedostanú.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/doxx.mjs` plánuje `GetOfferList` pre dnešok a zajtrajšok, pri horizonte nad 48 hodín aj pre
pozajtrajšok. `GetOfferEventDetail` žiada podľa `eventId` z plánov `wanted` a `hot`.

## Transport a protokoly

`DoxxCollector` vykonáva požiadavky POST v karte Chrome. `CaptureSource` rozlišuje odpovede podľa pôvodu,
cesty a tela požiadavky. Pri spracovaní detailu používa pôvodné polia `Event.SportID` a `Event.LiveBetting`.

## Úvodný stav a priebežné aktualizácie

Detail určuje množinu trhov. Novší prehľad prepíše len ceny, ktoré vrátil, a neodstráni ostatné trhy detailu.
Pri oneskorenom doručení detailu zachová `_merge()` v `cdp_source.py` novšie ceny z prehľadu.

## Prečo táto stratégia

Zoznam pokrýva viac udalostí naraz, detail dopĺňa vysvetlivky a ďalšie trhy. Cielené plánovanie šetrí
požiadavky, ale čakajúce detaily môžu pri veľkej ponuke zostarnúť.

## Znovupoužité spoločné komponenty

`DoxxCollector` preberá z `NikeCollector` metódy `get()`, `wanted()` a `hot()`. Poradie požiadaviek určuje
vlastnou metódou `next()`. `CaptureSource` skladá dávky cez `BatchBuilder`. Scanner používa spoločný
`BaseChromeAdapter` pre Gateway aj pre explicitný export.

## Mapovanie na kontrakt

`mapping.py` viaže `EventID` → `EventChanceTypeID` → `OddsID`. Typ trhu určuje `ChanceTypeID`. Pri doloženej
sade výsledkov má odvodený dvojtip vlastné ID s príponou `/double`.

## Konfigurácia, spustenie, testy

Bez `INGEST_REMOTE` pre `doxxbet` číta Scanner `/odds/v1` z `CDP_GATEWAY_URL`. Pri explicitnom exporte
použije register `REMOTE_ADAPTER` a Runner prázdnu adresu odmietne. Zber vyžaduje
samostatný automat v Chrome a Gateway; `serve` ich nespustí. Offline test z dočasného adresára s `PYTHONPATH`
nastaveným na koreň repozitára: `python -m surebet.bookmakers.doxxbet.tests`.

## Ladenie

Pri `parse_error` skontroluj prítomnosť pôvodných polí detailu a režim `collect_all`. Ak chýbajú vedľajšie
trhy, porovnaj plán `wanted` s časom posledného detailu.

## Známe obmedzenia

Prehľad nemusí obsahovať výbery dvojtipu. Otvorený výsledok 1/X/2 ho preto nepotvrdzuje ani znovu neotvára.
Zdroj uvádza `Coverage.complete=False`.
