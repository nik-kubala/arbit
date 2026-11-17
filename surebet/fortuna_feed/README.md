# Fortuna browser feed 0.3.3

Zber verejných kurzov v bežnom Chrome, integrovaný do existujúceho validačného dashboardu. Navigačné karty iba objavujú zápasy; samostatná zberová karta otvára jeden vlastný SockJS/STOMP odber LIVE trhov a plánovane sťahuje REST detaily LIVE aj PREMATCH. Receiver overuje súvislý protokol 2 a `FeedHub` používa existujúci Fortuna parser, modely a `LiveSync`.

## Spustenie

Kompletný postup párovania, nastavení a použitia: [Fortuna – spustenie a sledovanie](../../docs/fortuna-spustenie.md).

Z koreňa repozitára:

```bash
./venv/bin/python -m surebet.fortuna_validation --port 8768 --storage /tmp/surebet-fortuna-validation
```

Dashboard/receiver je jeden proces na **http://127.0.0.1:8768/**. Starý samostatný server na 8769 a `python -m surebet.fortuna_feed.receiver` už nepoužívaj. Server štartuje OFFLINE a nič neposiela Fortune.

V Chrome načítaj rozbalené `surebet/fortuna_feed/chrome_extension`, skopíruj jeho ID do sekcie **Browser**, vygenerovaný token/receiver URL ulož v popupe a až potom v dashboarde výslovne potvrď **Start**. Netreba ručne otvárať každý zápas. Predvolený adaptívny pool 2–8 navigačných kariet (maximum 32) dopĺňa jedna zberová karta; športy/ligy sa získavajú dynamicky, nie whitelistom.

## Hranice dôvery

- Vyžaduje Chrome **125+**. CDP číta sieť cez `Network.enable` / `Network.getResponseBody` na vlastnej karte aj jej dedicated workeroch. `Target.setAutoAttach` pripája iba workery; `Runtime.runIfWaitingForDebugger` ich po zapnutí capture ihneď uvoľní. Pri chybe uvoľnenia sa relácia odpojí cez `Target.detachFromTarget`, prípadne celý debugger vlastnej karty. JavaScript zberovej karty sa spúšťa cez `chrome.scripting` v ISOLATED world, nie cez CDP; používa pôvod stránky a jej CORS. Volá iba verejné REST/WS ponuky, bez prihlasovania či stávok.
- Control aj ingest používajú POST na loopback s párovacím tokenom a presným `chrome-extension://ID` pôvodom. Chrome background GET pôvod neposiela; chýbajúci alebo cudzí Origin sa neakceptuje.
- Neposielajú sa cookies, autorizácia, CONNECT prihlasovacie hlavičky ani session query. Citlivé kľúče vo vnorenom REST/WS JSON a tokeny v URL sa odstránia už pred frontou/HTTP prenosom, nie až v receiveri. Neznáme verejné trhy/outcomes a ich polia zostávajú. Verejné SUBSCRIBE/UNSUBSCRIBE sa redukujú na údaje potrebné pre kontinuitu.
- ACK patrí presnej receiver epoch/client/run/tab/generation identite a potvrdzuje len súvislý prefix seq. Medzera alebo strata capture ukončí beh, nie ticho zmaže STALE.
- LIVE baseline musí začať až po verejnom SUBSCRIBE na tom istom fyzickom sockete. Snapshot z iného socketu alebo spred odberu je diagnostický. Reconnect potrebuje novú kvalifikovanú snímku; poradie REST/WS, odstránenia a nejednoznačnosti rieši existujúci `LiveSync`.
- Všetky získané raw trhy sú viditeľné vrátane nepodporovaných. Pre scanner platí prísnejší per-fixture `usable`/`confirmed_at` gate.
- **BROWSER_REST** porovnáva pôvodnú natívnu odpoveď s parserom pomocou samostatného raw projektora. Nie je to nezávislá sieťová vzorka ani `WEB_UI` dôkaz.
- Stop zachová viditeľné STALE dáta, zatvorí len vlastné karty a deaktivuje scanner export. Ručne odovzdanú/cudziu kartu nezatvára ani nenaviguje; pri odovzdaní zberovej karty zruší iba svoj WS a fetch požiadavky, nie natívne spojenia stránky. HTTP 429 zníži tempo na polovicu a pozastaví nové REST požiadavky aj navigácie podľa celočíselného Retry-After (5–900 s, inak 60 s); počas pauzy sa tempo znova nepôli a nevytvára sa ani náhradná zberová karta. 403/challenge/blocked, odmietnutý WS mimo 429 a STOMP ERROR sú terminálne, bez automatického nového behu či obchádzania.
- Nový Start/reštart resetuje browser dáta v pamäti. JSON/CSV export výsledkov nie je plný capture archív. Celkové pokrytie skutočnej ponuky sa bez nezávislého menovateľa netvrdí.

## Voliteľné pripojenie scannera

Na diagnostiku scanner nepotrebuješ. Export `/odds/v1/*` je predvolene zatvorený (gate dashboardu) – použiteľný je až po samostatnom potvrdení exportu v paneli. Až potom môže scanner čítať zber cez `BOOKMAKERS=fortuna` a `INGEST_REMOTE=fortuna=http://127.0.0.1:8768` (koncové body `/odds/v1/sources` a `/odds/v1/changes`, `wire.RemoteAdapter`). Scanner tak získa oddelené LIVE a PREMATCH zdroje. LIVE vyžaduje individuálne potvrdenú kontinuitu; PREMATCH exportuje všetky trhy potvrdeného detailu budúcich zápasov, ktorých detail nie je starší než dvojnásobok cieľového intervalu (60/180/600/1800 s podľa času do začiatku; `2 × tier` uplatní most scannera). Globálny ping nepotvrdzuje všetky zápasy. Nezapínaj súčasne priamy `FORTUNA_LIVE=1` zber. Bez reálneho overenia nejde o záruku úplnosti.

Tempo REST detailov začína na 2 req/s a adaptívne rastie bez pevného rýchlostného stropu; chyby/latencia ho znižujú, minimum je 0,2 req/s. Súbežnosť je najviac 16 a navyše rezervuje 8 MB na každú rozbehnutú odpoveď zo 48 MB rozpočtu fronty (pri prázdnej fronte najviac 6). Nedostupný receiver pozastaví nové sťahovanie. Dokončenie detailu potvrdzuje až celé prijaté pole v hube; stratené či poškodené telo sa po minimálne 15 s znovu naplánuje.

## Offline testy

```bash
./venv/bin/python -m surebet.fortuna_feed.tests
```

```bash
./venv/bin/python -m surebet.fortuna_validation.tests_browser
```

```bash
node surebet/fortuna_feed/chrome_extension/selftest.mjs
```

Voliteľný skutočný Chromium proti **výlučne localhost** HTTP/WS mocku, po inštalácii Playwright/Chromium podľa hlavného návodu:

```bash
./venv/bin/python -m surebet.fortuna_feed.e2e --collector-only
./venv/bin/python -m surebet.fortuna_feed.e2e
```

Mock používa pôvodný golden detail 1 706 trhov / 2 796 outcomes, druhý API origin s presným CORS a syntetickú stránkovú štruktúru. Samostatná zberová karta získava LIVE41 cez vlastný STOMP socket a REST; natívny Blob worker a stránkový socket overujú izoláciu. Samostatná brána `--collector-only` dokazuje pôvod stránky, absenciu preflightu a návštevy detailov, opakovanie poškodeného tela a LIVE/PREMATCH export. Celý scenár navyše overuje 429 pauzu a pokračovanie, 403 stop, ownership a adaptáciu navigačného poolu. Syntetický mock nie je dôkaz reálnej kapacity ani prijatia na Fortune.

`python -m surebet.fortuna_feed --record /tmp/fortuna-capture.jsonl` je iba offline replay protokolu 2 pre záznam vytvorený programovým `Receiver(record=...)`. Štandardný dashboard teraz nemá CLI voľbu na plný capture archív; neprisľubuje automatické zaznamenávanie každej správy.

## Zmeny 0.3.3

- Browser panel posudzuje vek PREMATCH detailu rovnakou bránou `2 × tier` ako scanner; pri cieli 1 800 s ho už po 900 s nesprávne neoznačí STALE. LIVE naďalej určuje `LiveSync`, nie vek poslednej zmeny ceny.
- Dokončenie navigácie vychádza iba z prvého úspešného dokumentu pôvodnej cieľovej cesty capture generácie (HTTP 200/304), nie z cesty zdroja menenej po presmerovaní. Obe poradia presmerovania a CDP loadu sú pokryté regresiou. Iframe ani opakované načítanie už neposúvajú čas dokončenia; HTTP chyba dokumentu sa nevydáva za úspešný load. Skutočné timeouty zostávajú viditeľné.
- Úspešné `codebook/timeFilters` a `tournament/{id}/outrights` patria medzi známe ignorované odpovede, nie `rest_unhandled`. Outrights sa tým nezačali parsovať ani exportovať ako zápasy; HTTP chyby a neznáme endpointy sa naďalej hlásia.
- Po aktualizácii zastav beh, reštartuj Python dashboard, obnov rozšírenie **0.3.3**, znova spáruj a spusti nový beh. Už zachytené diagnostiky starého behu sa spätne neprepisujú.

## Zmeny 0.3.2

- PREMATCH plán zberu obsahuje iba zápasy, ktorých posledný úspešný detail je starší než tier (60/180/600/1 800 s); nikdy nestiahnuté a neúspešné detaily sa opakujú ako doteraz. Zberač už nesťahuje dokola všetko, takže AIMD tempo rastie iba po skutočný dopyt.
- Po zachytení detailu zberovej karty sa uvoľnený slot doplní hneď ďalším krokom (ak už nebeží). Zber tak nie je obmedzený 1 s tickom na ~5–6 detailov/s; limity 16 inflight, rozpočet fronty 48 MB / 8 MB na detail a pacer sa nemenia.

## Zmeny 0.3.1

- Tokenový zásobník zachová zlomkové tempo aj pri oneskorení ticku; AIMD sa už nezasekne na 2,5 req/s. Kapacita je `max(1, 2 × rate + 1)`: dve sekundy tempa plus zvyšný token. Limity súbežnosti a rezervácie fronty sa nemenia.
- Predvolená pauza po celom kole objavovania je 1 800 s namiesto 60 s; zber detailov a LIVE WS pokračujú nezávisle.
- Očakávané štruktúrne 404 zahŕňajú aj metadáta turnaja/kategórie a zoznam turnajov športu (aj LIVE). Nezvyšujú HTTP chyby; `not_found` naďalej nastavuje iba neprítomný zoznam zápasov. Chyby detailov a `/live/sports` zostávajú viditeľné.
- Turnaj bez `fixtures` alebo s `fixtures: null` zostáva v katalógu a zvýši `catalog_no_fixtures`; nesprávny typ zostáva chybou. Prípadný presun dát pod iný kľúč by bol viditeľný iba na tomto počítadle.
- Navigácia odmieta `null`, `undefined`, `statistiky`; rozšírenie, hub a controller používajú rovnaký zoznam zakázaných segmentov.
- `fixtures_total` a `fixtures_with_markets` počítajú iba neukončené zápasy s modelom; `fixtures_deleted` a `fixtures_detail_only` ich odlišujú od uchovaných záznamov. Dashboard zobrazuje aj počet ukončených; store sa nemaže.

## Zmeny 0.3.0

- Zberová karta pre LIVE odbery a plánované REST detaily; navigačné karty už nenavštevujú zápasy. Odstránené nastavenia pobytu na detaile a výberového maxima zápasov.
- Adaptívne REST tempo, rezervácia fronty a neterminálna brzda 429; dashboard zobrazuje „Zber kurzov“, „LIVE odbery“ a „Brzdenie 429“.
- Hub plánuje LIVE resynchronizácie pred PREMATCH podľa naliehavosti, opakuje nedoručené telá a exportuje PREMATCH s vekovou bránou. Export vychádza iba z posledného celého detailu; prehľadový cache ho nesmie prepísať ani oživiť odstránené trhy.
- Limit 16 platí až do spotrebovania tela, aj pri pomalých chybových odpovediach. Pri SPA odovzdaní zberovej karty sa vlastné spojenia ukončia, natívne zostávajú.

## Zmeny 0.2.1

- Zachytávanie natívnych REST/WS z dedicated workerov. Telá sa čítajú z presnej CDP relácie; request/socket ID nekolidujú so stránkou ani iným workerom. Zánik workera zavrie iba jeho sockety, stará generácia nesmie obnoviť dáta.
- `fixtures/count` povoľuje nezáporný celočíselný JSON počet; ostatné odpovede naďalej vyžadujú objekt alebo pole. Očakávané 404 na `sport/{id}/races` a `tournament/{id}/matches` (aj LIVE) znamenajú absenciu; 404 detailu a skutočné chyby zostávajú viditeľné aj s dôvodovým kódom.
- Známe štruktúrne metadáta sa počítajú ako ignorované odpovede, nie incidenty. Neznáme cesty zostávajú v diagnostike, deduplikované podľa šablóny cesty namiesto každého ID.
- Panel odlišuje zápasy so získanými raw trhmi (`fixtures_with_markets`) od použiteľných LIVE (`fixtures_usable`). Ručný Stop má neutrálny stav; dáta zostávajú STALE a export vypnutý.

