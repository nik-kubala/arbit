# Niké – integrácia

[Balík `nike`](../../../surebet/bookmakers/nike/) · `INFO.bookmaker=NikeSK` · rodina `Nike` · [web](https://www.nike.sk/)

Stav k 26. 12. 2026: [offline meranie](COVERAGE.md) a [rozsah overenia](VERIFICATION.md).

## Čo adaptér zbiera

Zdroj `prematch` v `cdp_source.py` spája menu NikeOne, zoznamy zápasov a detaily s kurzami. Simulované
udalosti rozpoznané cez `is_srl_event()` vynechá; začiatok in-play uzavrie predzápasovú ponuku.

## Objavovanie zápasov a trhov

`tools/bet365-cdp/nike.mjs` načíta športy z `init-data/portal`, prechádza `boxes/search/portal` pomocou
kurzora a vyžiada `boxes/extended/sport-event-id` pre vybrané zápasy. Každý reťazec strán má vlastný koniec.

## Transport a protokoly

Zberač v Chrome odovzdáva cez Gateway odpovede JSON z NikeOne spolu s časom prijatia a údajmi o priebehu
stránkovania. `NikeAdapter` číta iba export cez `RemoteAdapter`.

## Úvodný stav a priebežné aktualizácie

Zoznam objaví zápas, detail dodá význam trhov. Novší prehľad môže potvrdiť len vrátené trhy. Pri neúplnom
prechode sa zápas neodstráni. Ak v úplnom prehľade prvýkrát chýba, `_settle()` pozastaví jeho detail.
Odstránenie vyžaduje ďalší úplný prechod po uplynutí platnosti.

## Prečo táto stratégia

Oddelené plánovanie zoznamov a detailov umožňuje zohľadniť čas štartu a vek cien.
`adapter.build()` vytvorí čítač Gateway. Pri explicitnom exporte používa Runner priamo
`REMOTE_ADAPTER = NikeAdapter`, aby zachoval odkazy na zápasy bez spustenia zberača.

## Znovupoužité spoločné komponenty

`BatchBuilder` prenáša zmeny obsahu aj potvrdenia jednotlivých trhov. `PrematchFreshnessPolicy` určuje ich
platnosť. Spracovanie boxov a tipov ostáva v `mapping.py` a `cdp_source.py`.

## Mapovanie na kontrakt

`sportEventId` označuje zápas, `betId` trh a `marketId` jeho typ. Výber určuje `tip` v bunke `selectionGrid`.
Opakované kódy tipov nepreukazujú presný výber. Účastníci sa priradia pri šablóne `H2H` s dvojicou mien.

`validationRules.minMultiple > 1` vylúči sólo stávku aj pri nezmenenom kurze a čase (`combo_only`).
Obmedzenie platí pre obe časti rozdeleného trhu 1X2/dvojtip. Tipy sa spájajú len pri zhode `betId`
aj definície stávky (typ, parametre, variant a rozsah). Pri zhode časov alebo zhodnej podmnožine
tipov možno zákaz sprísniť bez obnovenia cien. `extra.min_multiple_at` označuje posledný dôkaz
zákazu, ak sa jeho čas líši od času ceny. `detail_confirmed_at` označuje pôvod detailu.
Úplný detail môže odstrániť trh. V rámci toho istého zápasu si `_Detail` ponechá identitu,
minimum a čas zákazu. Pri návrate sa použijú len aktuálne ceny a potvrdenia. Zákaz zruší až novší
úplný detail s celočíselným `minMultiple=1`, zhodným zápasom, tímami, štartom a overenou
mriežkou zahŕňajúcou všetky uložené tipy. Zoznam ani neúplný detail na zrušenie nestačia.

## Konfigurácia, spustenie, testy

Pri povolenom zdroji číta Scanner `/odds/v1` z `INGEST_REMOTE` alebo `CDP_GATEWAY_URL`. Zber vyžaduje
samostatný automat v Chrome a Gateway; `serve` ich nespustí. Offline test z dočasného adresára s `PYTHONPATH`
nastaveným na koreň repozitára: `python -m surebet.bookmakers.nike.tests`.

## Ladenie

Pri chýbajúcich zápasoch porovnaj `chains_open` a `Coverage.gaps` s katalógom menu. Pri starých kurzoch
skontroluj `overview_reconfirmed_markets` a čas detailu.

## Známe obmedzenia

Menu sa striedajú po častiach. Zastavenie na limite strán, chýbajúci kurzor alebo opakovanie strany nedokazuje
koniec ponuky. Ani úplný detail jedného zápasu nepotvrdzuje celé menu.

Pamäť chýbajúcich trhov má limit 64 pravidiel na zápas, 32 tipov na kľúč, 16 parametrov
a 256 znakov na textovú zložku kľúča. Pri prekročení sa pozastaví výstup zápasu do konca
jeho životného cyklu. Vymazaním celého zápasu alebo potvrdenou zmenou štartu pamäť zaniká.
