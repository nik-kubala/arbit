# {{BOOKMAKER}} – integrácia

<!-- Šablóna. Každé tvrdenie musí mať zdroj: súbor:riadok, záznam vo fixtures alebo test. Čo nie je
     overené, označ slovom NEOVERENÉ. Nadpisy `##` nemeň – kontroluje ich scripts/check_integration.py. -->

Adaptér: `surebet/bookmakers/{{KEY}}/` · identita kurzov `{{BOOKMAKER_ID}}` (rodina `{{FAMILY}}`) · web {{SITE}}
Stav: {{produkčne overené | overené na záznamoch | rozpracované}} · posledné overenie {{DÁTUM}}

## Čo adaptér zbiera

<!-- PREMATCH/LIVE, ktoré športy, či všetky trhy, čo vedome nie a prečo. -->

## Objavovanie zápasov a trhov

<!-- Reťazec enumerácie: športy -> súťaže -> zápasy -> trhy. Pre každý krok endpoint/správa, stránkovanie,
     ako sa spozná koniec zoznamu, ako sa zistí nový/zrušený zápas a trh. -->

## Transport a protokoly

<!-- REST / WebSocket / STOMP / Socket.IO / …; hlavičky, limity, čo robí server pri 401/403/429. -->

## Úvodný stav a priebežné aktualizácie

<!-- Čo je snímka, čo delta, ako sa zaručí kontinuita (verzie, poradie, okno snímky), čo sa stane pri
     výpadku, duplicite, správe mimo poradia, novom spojení. Ktorý stav robí zdroj nepoužiteľným (Health). -->

## Prečo táto stratégia

<!-- Zvažované alternatívy a dôvod voľby (aj to, čo sa skúsilo a nefungovalo). -->

## Znovupoužité spoločné komponenty

<!-- surebet/ingestion/* a transport/*; čo ostalo špecifické pre stávkovku a prečo. -->

## Mapovanie na kontrakt

<!-- Identita zápasu/trhu/výberu, šport (natívne ID -> scanner), čas, účastníci, vek kurzu (confirmed_at,
     max_age). Tabuľka klasifikovaných trhov: natívny typ -> Semantics -> dôkaz o vyhodnotení. -->

## Konfigurácia, spustenie, testy

<!-- Presné premenné .env, príkazy na spustenie, príkazy testov. -->

## Ladenie

<!-- ingest_status.json, `python -m surebet.ingestion status|explain`, typické poruchy a čo znamenajú. -->

## Známe obmedzenia

<!-- Všetko, čo nie je zbierané, overené alebo je krehké. Bez tejto časti dokument nie je hotový. -->
