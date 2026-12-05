# PREMATCH replay

`replay/provenance.json` uvádza pre každý súbor pôvod, rozsah orezania a typ dôkazu. Päť záznamov pochádza z už uložených odpovedí zo 16. 11. 2026: dva detaily rovnakého zápasu, dva pohľady v2 a jeden zoznam súťaže. Ide o dekódované JSON telá, nie sieťové prenosy. Dva súbory `synthetic_*` sú ručne vytvorené kontrolné prípady; syntetický v3 pohľad nie je meranie efektivity v3. Staršie záznamy hádzanej a LIVE zostávajú v `surebet/tipsport_feed/fixtures` a neduplikujú sa.

Príkaz z koreňa repozitára: `python -m surebet.bookmakers.tipsport.replay_eval surebet/bookmakers/tipsport/fixtures/replay`. Počty sa párujú podľa `(matchId, eventId, oppId)`; časový odstup je uvedený pri každom porovnaní.