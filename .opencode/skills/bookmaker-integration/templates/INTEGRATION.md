# {{BOOKMAKER}} – integrácia

<!-- Šablóna. Každé tvrdenie musí mať zdroj: súbor:riadok, záznam vo fixtures alebo test. Čo nie je
     overené, označ slovom NEOVERENÉ. Nadpisy `##` nemeň – kontroluje ich scripts/check_integration.py. -->

Adaptér: `surebet/bookmakers/{{KEY}}/` · identita kurzov `{{BOOKMAKER_ID}}` (rodina `{{FAMILY}}`) · web {{SITE}}
Stav: {{produkčne overené | overené na záznamoch | rozpracované}} · posledné overenie {{DÁTUM}}
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

## Čo adaptér zbiera

<!-- PREMATCH/LIVE, ktoré športy, súťaže, zápasy, trhy, výbery a ceny; čo vedome nie a prečo.
     Automatické objavovanie vs. iba otvorené pohľady. Ručné karty nie sú komplexné pokrytie. -->

## Objavovanie zápasov a trhov

<!-- Reťazec enumerácie: športy -> súťaže -> zápasy -> trhy. Pre každý krok endpoint/správa, stránkovanie,
     ako sa spozná koniec zoznamu, ako sa zistí nový/zrušený zápas a trh. -->

## Transport a protokoly

<!-- REST / natívny WebSocket / SignalR / STOMP / SSE / polling / hybrid; doložený protokol a verzia,
     legitímna autentifikácia alebo anonymná relácia, jej vznik/obnova, limity a STOP pri odmietnutí.
     Pri pollingu: initial_rps, adaptive_ceiling_rps, hard_max_rps, zdroj oprávneného stropu, podmienky
     zníženia a obnovy, persistencia a meranie deadline backlogu. Pri pasívnom transporte označ N/A.
     Výskumný HAR/DevTools/Chrome Relay odlíš od skutočných produkčných závislostí. Bez tajných hodnôt. -->

## Úvodný stav a priebežné aktualizácie

<!-- Čo je snímka, čo delta, ako sa zaručí kontinuita (verzie, poradie, okno snímky), čo sa stane pri
     výpadku, duplicite, správe mimo poradia, novom spojení. Ktorý stav robí zdroj nepoužiteľným (Health). -->

## Prečo táto stratégia

<!-- Povinný native-first rozhodovací záznam podľa references/architecture.md:
     preskúmané legitímne natívne cesty a dôkazy, potvrdené blokery oddelene od hypotéz,
     porovnanie pokrytia, čerstvosti, spoľahlivosti a prevádzkovej zložitosti; dôvod voľby.
     Browser-dependent výnimka: presný rozsah (automatický vs. ručne otvorené pohľady) a dôvod,
     prečo natívna cesta nestačí. Bez výnimky uveď natívny zber bez povinnej browser session.
     Jeden odmietnutý klient nie je dôkaz nemožnosti všetkých natívnych ciest. -->

## Znovupoužité spoločné komponenty

<!-- surebet/ingestion/* a transport/*; čo ostalo špecifické pre stávkovku a prečo. -->

## Mapovanie na kontrakt

<!-- Identita zápasu/trhu/výberu, šport (natívne ID -> scanner), čas, účastníci, vek kurzu (confirmed_at,
     max_age). Tabuľka klasifikovaných trhov: natívny typ -> Semantics -> dôkaz o vyhodnotení. -->

## Konfigurácia, spustenie, testy

<!-- Presná konfigurácia a jeden štartovací príkaz BOOKMAKERS=<key> python -m surebet.ingestion serve,
     testovacie príkazy, adresa /odds/v1 a pripojenie univerzálneho Inspectora.
     Vymenuj všetky runtime závislosti; skryto spustený Chromium stále znamená browser-dependent zber.
     Pri schválenej výnimke uveď odlišný postup a manuálne kroky, nie natívnu pripravenosť. -->

## Ladenie

<!-- ingest_status.json, `python -m surebet.ingestion status|explain`, typické poruchy a čo znamenajú. -->

## Známe obmedzenia

<!-- Všetko, čo nie je zbierané, overené alebo je krehké. Bez tejto časti dokument nie je hotový. -->
