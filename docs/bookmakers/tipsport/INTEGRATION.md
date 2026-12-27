# Tipsport SK – integrácia

[Balík `tipsport`](../../../surebet/bookmakers/tipsport/) · `INFO.bookmaker=TipsportSK` · rodina `Tipsport` · [web](https://www.tipsport.sk)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

Gateway spracúva PREMATCH ako `prematch-cdp`. Samostatný prijímač rozšírenia `surebet/tipsport_feed` má zdroje
`prematch` a `live`. Do in-play vetvy sa údaje z `prematch-cdp` nezapisujú.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/tipsport.mjs` prechádza zoznam `v2/offer` podľa `pagination.nextPage`. Pohľady `v3/offer`
aktualizujú vybrané trhy naprieč zápasmi. Detail `v3/matches` dodá tabuľky a bunky jedného zápasu.

## Transport a protokoly

PREMATCH zberač v Chrome odovzdáva cez Gateway odpovede REST v obálke `tipsport-cdp-upload/1`. Staršia vetva
rozšírenia prijíma dáta pasívne z kariet otvorených obsluhou a používa vlastný `HubExport`.

## Úvodný stav a priebežné aktualizácie

Pri porovnaní dvoch pozorovaní bunky rozhoduje čas začiatku požiadavky. Ak chýba, používa sa čas prijatia.
Prázdna bunka nič nepotvrdí. Iba úplný detail môže odstrániť chýbajúce trhy vo svojom rozsahu; oneskorený
detail neprepíše novší pohľad.

## Prečo táto stratégia

Zoznam objavuje zápasy, pohľady aktualizujú trhy viacerých zápasov naraz a detail vysvetľuje ich štruktúru.
`native_detail.py` je parser. Získanie odpovedí v tejto vetve vyžaduje Chrome.

## Znovupoužité spoločné komponenty

Obe cesty používajú `BatchBuilder` a export `/odds/v1`. `cdp_source.py` skladá bunky, `hub_source.py` prekladá
stav prijímača rozšírenia. `mapping.py` určuje význam trhov. Runner číta explicitný export cez
`BaseChromeAdapter`. Predvolený `TipsportAdapter` pridáva stav prijímača a čaká na prvú úspešnú snímku.

## Mapovanie na kontrakt

Trojica `match_id`, `event_id`, `opp_id` odlišuje zápas, trh a výber. `GROUP_ALL.tableIds` musia byť prítomné
v `eventTables`; proti úplnosti môže svedčiť aj `countEventTables`.

## Konfigurácia, spustenie, testy

Pri explicitnom `INGEST_REMOTE` pre `tipsport` použije Runner `build_remote()`. Lokálny `adapter.build()`
vždy číta prijímač na `TIPSPORT_SK_LIVE_URL`. Priame `TipsportAdapter.from_config(INFO)` použije
prijímač iba pri chýbajúcom kľúči `tipsport`. Ak je kľúč prítomný, vyžaduje rovnako ako Runner
text s aspoň jednou neprázdnou adresou exportu, inak vyvolá `AdapterUnavailable`. Offline test z dočasného adresára
s `PYTHONPATH` nastaveným na koreň repozitára: `python -m surebet.bookmakers.tipsport.tests`.

## Ladenie

Najprv over názov zdroja v `/odds/v1/sources`. Pri `prematch-cdp` skontroluj `pending.fixtures`, úplnosť
detailu a fázu zápasu. Nejednoznačné `inLive` nestačí na otvorenie ponuky.

## Známe obmedzenia

PREMATCH zber filtruje simulácie SRL a odmieta údaje tretej strany. Obnova chýbajúcich buniek potrebuje nový
dôkaz pre konkrétny výber. Staršia vetva závisí od rozsahu otvorených kariet.
