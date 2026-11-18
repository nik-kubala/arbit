# Bet365 – správa o overení integrácie

Dátum: 2026-11-17 · Adaptér: `surebet/bookmakers/bet365/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Zadanie: integrácia Bet365, verejný web `https://www.bet365.com`, rozbor používateľových HAR záznamov a zachovanie natívnych ponúk bez vymyslenej sémantiky. Použité boli pôvodné futbalové LIVE a hokejové HAR, `PREMATCH aktualizácie a reload.har`, `Úplný katalóg hokeja.har` a dodané poznámky. Sanitizované verejné odpovede a prichádzajúce cenové rámce sú v štyroch gzip fixtures; pôvodné HAR so session údajmi zostávajú mimo repozitára. Proveniencia a odstránené polia sú vo `fixtures/README.md`.

Implementované: natívny parser a stromový reducer F/U/I/D, mapovanie do kontraktu, pasívne Chrome rozšírenie, lokálny receiver, collector-side `HubSource`/`HubExport`, štandardný `/odds/v1`, `RemoteAdapter` a selektívne vypnutie starých Bet365 vetiev. Tipsport ani spoločný arbitrážny engine sa nemenia. Žiadne automatické sťahovanie kurzov z Bet365, umelé subscriptions, prihlásenie ani stávky.

## Spôsob objavovania

Hlavným dôkazom sú používateľove záznamy. Verejný katalóg a oficiálne futbalové/hokejové pravidlá boli otvorené v prehliadači. Pri samostatnom skúšaní stránky hlavné cenové sockety skončili bez cenových dát; úspešná živá akvizícia sa tým nepreukázala a príčina nie je určená. Z tohto pozorovania nevyvodzujeme neexistenciu streamu ani konkrétne odmietnutie serverom.

Vývojárske automatizované overenie prebehlo výhradne proti localhost HTTP/WS mocku v izolovanom Chrome for Testing, nie proti skutočnému bookmakerovi. Mock používal sanitizovaný coupon a PM F rámce, kickoff bol posunutý do budúcnosti. Jeho cenový U je syntetický. Produkčný PulseScore kľúč sa pri overovaní nepoužil; test konštrukcie pôvodných LIVE providerov blokuje štart ich sieťového vlákna.

## Spustené overenia

| Príkaz alebo scenár | Interpret / prostredie | Pozorovaný výsledok |
|---|---|---|
| `PULSESCORE_KEY= venv/bin/python -m surebet.tests` | Python 3.11.15, offline | `Všetky testy prešli` po posledných opravách; 22.76 s |
| `PULSESCORE_KEY= <izolované-venv-3.14>/bin/python -m surebet.tests` | Python 3.14, rovnaký `requirements.txt` | `Všetky testy prešli` po posledných opravách; 20.70 s |
| `venv/bin/python -m surebet.bookmakers.bet365.tests` a cielené `tests_mapping`, `tests_zap`, `tests_hub` | Python 3.11, sanitizované fixtures | Návrat 0; zachovanie ponúk, stromové mutácie a reálny engine vrátane odmietnutia neštandardného look-alike |
| `venv/bin/python -m surebet.ingestion evidence bet365` | Python 3.11 | Návrat 0; celý aktuálny generovaný výstup vložený do `COVERAGE.md` |
| `PULSESCORE_KEY= venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py bet365` | Python 3.11 | Návrat 0; `passes the integration gate`, 43 aktuálnych evidence riadkov, 0 zastaraných; vyžadované obe plné sady aj izolované demá sú overené vyššie a nižšie |
| `python -m surebet.main --demo --once` podľa izolácie v koreňovom README | Samostatný dočasný CWD pre Python 3.11 aj 3.14; všetky štyri `TELEGRAM_*` prázdne, `PULSESCORE_KEY` prázdny | Obe návrat 0; 4 zápasy, 4 surebety; Telegram nenastavený, iba konzola |
| `python -m surebet.ingestion status --file <dočasný-ingest_status.json>` | Skutočný `runtime.Runner` nad localhost `RemoteAdapter`, súbor vytvorený mimo repozitára | Návrat 1 zámerne: aktuálny stav spred 0 s, Bet365 `collect_errors=0`, PM použiteľný; HTTP nepoužiteľné a úplnosť neoverená sa zobrazia ako problémy |
| `python -m surebet.ingestion explain bet365 202407734 --url http://127.0.0.1:8771` | Čerstvý localhost collector po natívnych PM F | Návrat 0; výsledkový trh bez odmietnutia, ceny 7.0/5.5/1.38; BetBoost bez sémantiky s dôvodom odmietnutia |
| Reálny Chrome popup → debugger Network → receiver → `/odds/v1` → `RemoteAdapter` → `OddsStore` → bridge → engine | Chrome for Testing, localhost, aktuálna implementácia | Kurzy 7.0/5.5/1.38; oproti OtherBook 1.1/1.1/1.6 vznikol jeden skutočný surebet Bet365 + OtherBook |
| Navigácia v tom istom dokumente → nová HTTP identita a F na pôvodnom sockete → U → zavretie socketu | Rovnaký localhost Chrome beh | Navigácia odobrala všetky kurzy; obnova vrátila 7.0/5.5/1.38; syntetické U zmenilo home na 8.0; zavretie opäť odobralo všetky kurzy |
| Stratené HTTP ACK pri ďalšej správe vo fronte | Skutočný service worker rozšírenia a localhost receiver so zahodenou odpoveďou | Po oprave pokusy `[6]`, `[6]`, `[7]`: prvé dva payloady presne rovnaké, ďalší kontakt oddelený; bez duplicitnej aplikácie |
| Replay skutočného vloženia výberu 483231698 a následných zmien | Sanitizovaný LIVE záznam, aktuálny reducer aj mapper | Trh 50285 „Stávka na góly (0-0) / Pod“, rodič `6V204628515C1-G15-3_26_0`, konečný kurz 2.5; nevloží sa pod posledný nesúvisiaci trh |
| Receiver trust boundary | Skutočný lokálny HTTP server v offline sade | Cudzí Origin/Host 403, zlý Content-Type 415, veľké telo 413, chybný JSON 400, verejné bindovanie odmietnuté |

Popup bol otvorený, ovládaný a vizuálne skontrolovaný v skutočnom Chrome. Dočasné mocky, profily a servery nie sú súčasťou aplikácie. Logované chyby z úmyselne chybných Tipsport/scanner vstupov v plnej sade sú očakávané regresné scenáre, nie dôkaz sieťových požiadaviek na tieto služby.

## Pokrytie

Presné tabuľky sú v [COVERAGE.md](COVERAGE.md); nepredstavujú živé ani globálne pokrytie webu. Hokejové menu deklaruje 33 položiek vrátane virtuálneho športu, úplný priechod nie je potvrdený. Uchovávajú sa neklasifikované aj alternatívne ponuky vrátane samostatných kombinovaných CO/BI cien a ich komponentov. Šport sa odvodzuje z CL, nie z C1; hokejové OI/FI aliasy sa nestrácajú a poradie „A @ B“ sa neprehodí na falošnú domácu stranu.

Sémantiku má iba doložený futbalový výsledok riadneho času typu 40 s presnými rolami 1/X/2 v súťaži UEFA-NAT-LGE-A. Enhanced, kombinované, hokejové, LIVE a neznáme trhy zostávajú bez arbitrážnych kľúčov. HTTP ceny nikdy nevstupujú do arbitráže. Chýbajúce PM výsledky sa nedopĺňajú HTTP cenou; heartbeat, kontakt, oneskorená snímka ani patch po strate neobnovujú platnosť. Pozastavený predok nemá otvorené deti.

Regresie pokrývajú duplicitu, zmenu poradia a stratu lokálneho prenosu, reconnect, ticho s neskorým kontaktom, navigáciu, rovnaký milisekundový čas lifecycle, kickoff, nezávislé starnutie výsledkov, nejednoznačné IT, presun vnoreného podstromu, mazanie CO aj chybné vstupy. Obnoví sa iba nový F príslušného rozsahu po stratovej hranici. Lokálna sekvencia nie je prezentovaná ako bookmakerova upstream verzia.

## Neoverené predpoklady

- **Živá akvizícia a prirodzené PREMATCH U nie sú overené.** Potrebný je používateľom ručne spustený pasívny zber jednej verejnej karty: celý detail, vlastná PM zmena a nový kontrolný snapshot. U musí pochádzať zo správneho fyzického socketu; syntetický localhost test nie je tento dôkaz.
- **Úplnosť a kapacita webu nie sú zmerané.** Treba porovnať deklarovaný katalóg s otvorenými detailmi, vrátane lazily načítaných skupín. Neotvorené pohľady collector nezíska. Nastavené limity 30 s ceny a 15 s kontaktu nie sú meraním frekvencie bookmakerových zmien.
- **Hokejová sémantika nie je potvrdená pre konkrétne stĺpce.** K natívnemu typu/role treba pripojiť pravidlá vrátane predĺženia, nájazdov, regulácie a súťažných výnimiek. Pravidlá športu samy osebe nedokazujú význam nepomenovaného stĺpca.
- **Protokol neposkytol doloženú globálnu upstream sekvenciu.** Lokálne ACK/seq, fyzický socket, generácia, loss fence a časová expirácia chránia pozorovaný prenos; nepreukazujú nepozorovanú úplnosť celej služby.

## Obmedzenia a zostávajúca práca

**Integrácia je overená na záznamoch a localhost, nie ako ostrý nepretržitý zdroj zo živého webu.** Pasívny collector vyžaduje používateľom otvorené karty. Po prerušení alebo expirácii prestane poskytovať kurzy; neexistuje skrytý pollingový fallback ani automatické udržiavanie socketov.

Presný postup spustenia receivera, načítania rozšírenia a konfigurácie `BOOKMAKERS=bet365` / `INGEST_REMOTE=bet365=http://127.0.0.1:8771` je v [INTEGRATION.md](INTEGRATION.md). Zapnutie adaptéra selektívne nahradí PulseScore/DOM/extension vetvy rovnakej identity Bet365. Existujúce iné adaptéry v `BOOKMAKERS` zachovaj.

Ďalší krok: spustiť `python -m surebet.bookmakers.bet365.receiver`, v bežnom Chrome načítať `surebet/bookmakers/bet365/chrome_extension`, výslovne zapnúť vlastnú verejnú kartu a raz ju ručne obnoviť. Porovnať jej prirodzenú zmenu s `/status` a `python -m surebet.ingestion explain bet365 <id> --url http://127.0.0.1:8771`. `status` iba číta stavový súbor vytvorený scannerom; sám nepumpuje collector. Pri 401/403/429 alebo challenge ukonči zber tejto cesty.
