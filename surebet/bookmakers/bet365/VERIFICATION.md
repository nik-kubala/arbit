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
| `venv/bin/python -m surebet.bookmakers.bet365.tests{,_mapping,_hub,_zap,_receiver,_cutover}` (26. 11. 2026, oprava straty natívneho typu trhu v LIVE) | Python 3.11, sanitizované fixtures, offline | Všetky návrat 0; nové testy `tests_mapping.test_inplay_header_keeps_native_market_type` (51 LIVE trhov `1777`/`1778` už nemá prázdny `type_id`; bez opravy padne) a `test_column_header_id_is_not_a_market_type` (hlavička stĺpca `MA;ID=1;NA=Singapur` sa typom trhu nestane – syntetické telo aj reálny detail) |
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
| `venv/bin/python -m surebet.bookmakers.bet365.tests_receiver` (serverový režim) | Python 3.11, offline, `subprocess` + dočasný `INGEST_LOCK_DIR` | Návrat 0, 4 testy: zámky `Bet365-live` + `Bet365-prematch` obsadené, druhý receiver skončí s „producent už beží“ pred bindom; `SIGTERM` ukončí HTTP server s kódom 0 |
| `venv/bin/python -m surebet.bookmakers.bet365.tests_hub` | Python 3.11, fixtures | Návrat 0, 19 testov vrátane `test_access_denial_marks_sources_unusable_with_explicit_reason` (po `blocked` je celý export `usable=false` s dôvodom `blocked`), `test_recycled_tabs_do_not_exhaust_capture_contexts` (40 ukončených zberov neuvoľní limit 32 kontextov) a `test_late_message_of_released_capture_cannot_resurrect_or_export_it` |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_inspector.py bet365 --root . --inspector .` | Python 3.11, offline kontrakt + Inspector E2E | Návrat 0; 386/423 LIVE a 93/385 PREMACH trhov bezstratovo, burst 40 × 475 za 0,5 s, 0 odchádzajúcich spojení |
| `PULSESCORE_KEY= venv/bin/python -m surebet.tests` (po transplantáte) | Python 3.11.15, offline, bez PulseScore | `Všetky testy prešli ✅`, 73,64 s |
| `node test.mjs` v `tools/bet365-cdp` | Node v22.23.4, offline (atrapy CDP, žiadna sieť) | `bet365-cdp: všetky testy prešli ✅` – `StandalonePlanner` (katalóg → ligy → detaily) funguje bez serverového plánu |
| `node --test test-auto.mjs` v `chrome_extension` | Node v22.23.4, offline, atrapa `chrome` API (žiadny prehliadač) | Návrat 0, 14 testov: pripájanie nových kariet v auto režime, `sweep` otvorených kariet, `allowedPage()`, trvalá blokácia po 403, zrušenie blokácie prepnutím, odpojenie auto kariet, perzistencia ručného vypnutia, zlyhaný `Network.enable` ≠ blokácia, žiadna slučka po externom detachi, súbeh blokácie s visiacim `detach`/`attach` a ručného vypnutia s visiacim `detach` |

Pôvodný popup (zoznam kariet, „Zapnúť/Vypnúť zber“) bol otvorený, ovládaný a vizuálne skontrolovaný v skutočnom
Chrome. **Nový checkbox „Automatický režim (server)“ v tomto worktree v skutočnom prehliadači overený nebol** –
jeho logika je pokrytá `test-auto.mjs` s atrapou `chrome` API, samotné vykreslenie a správanie
`chrome.storage.local` v MV3 service workeri vyžaduje live overenie. Dočasné mocky, profily a servery nie sú
súčasťou aplikácie. Logované chyby z úmyselne chybných Tipsport/scanner vstupov v plnej sade sú očakávané
regresné scenáre, nie dôkaz sieťových požiadaviek na tieto služby.

## Pokrytie

Presné tabuľky sú v [COVERAGE.md](COVERAGE.md); nepredstavujú živé ani globálne pokrytie webu. Hokejové menu deklaruje 33 položiek vrátane virtuálneho športu, úplný priechod nie je potvrdený. Uchovávajú sa neklasifikované aj alternatívne ponuky vrátane samostatných kombinovaných CO/BI cien a ich komponentov. Šport sa odvodzuje z CL, nie z C1; hokejové OI/FI aliasy sa nestrácajú a poradie „A @ B“ sa neprehodí na falošnú domácu stranu.

Sémantiku má iba doložený futbalový výsledok riadneho času typu 40 s presnými rolami 1/X/2 v súťaži UEFA-NAT-LGE-A. Enhanced, kombinované, hokejové, LIVE a neznáme trhy zostávajú bez arbitrážnych kľúčov. HTTP ceny nikdy nevstupujú do arbitráže. Chýbajúce PM výsledky sa nedopĺňajú HTTP cenou; heartbeat, kontakt, oneskorená snímka ani patch po strate neobnovujú platnosť. Pozastavený predok nemá otvorené deti.

Regresie pokrývajú duplicitu, zmenu poradia a stratu lokálneho prenosu, reconnect, ticho s neskorým kontaktom, navigáciu, rovnaký milisekundový čas lifecycle, kickoff, nezávislé starnutie výsledkov, nejednoznačné IT, presun vnoreného podstromu, mazanie CO aj chybné vstupy. Obnoví sa iba nový F príslušného rozsahu po stratovej hranici. Lokálna sekvencia nie je prezentovaná ako bookmakerova upstream verzia.

## Serverový režim (feat/remote-server-deployment)

Overené offline, v pracovnom strome W, bez siete a bez PulseScore:

| Príkaz | Výsledok |
|---|---|
| `venv/bin/python -m surebet.bookmakers.bet365.tests` | návrat 0 |
| `venv/bin/python -m surebet.bookmakers.bet365.tests_hub` | návrat 0, vrátane `test_access_denial_marks_sources_unusable_with_explicit_reason` |
| `venv/bin/python -m surebet.bookmakers.bet365.tests_zap` | návrat 0, vrátane replaya `hockey-catalogue-deltas` a `hockey-live-deltas` |
| `venv/bin/python -m surebet.bookmakers.bet365.tests_cutover` | návrat 0, vrátane `test_unconfigured_native_collector_is_rejected` |
| `venv/bin/python -m surebet.bookmakers.bet365.tests_receiver` | návrat 0, vrátane zámkov (`Bet365-live`, `Bet365-prematch`) a SIGTERM |
| `cd surebet/bookmakers/bet365/chrome_extension && node --test test-auto.mjs` | návrat 0, 14 testov auto režimu rozšírenia |
| `node --check background.js && node --check popup.js` v `chrome_extension/` | syntaktická kontrola prešla |
| `venv/bin/python -m surebet.bookmakers.bet365.e2e_capture [--no-headless] [--keep]` | Chrome for Testing 149 (`headless=new` aj okno), lokálny HTTPS/WSS mock s reálnymi Zap rámcami, skutočné rozšírenie, skutočný receiver, externý CDP klient | Návrat 0 a `VŠETKO OK` v štyroch behoch (~17 s): auto režim zapnutý cez popup (ako operátor) pripojil kartu sám, `chrome.debugger` **funguje súčasne** s CDP klientom na tej istej karte, skutočné rámy prešli do `/odds/v1/changes` (ceny 1.38/5.5/7.0, `usable=true`), 403 na `contentapi/` dopyt zber zastavil (`blocked`) a auto režim sa znova nepripojil ani na novej karte |

Prevádzkové vlastnosti overené kódom a testom:

- Receiver pri štarte drží **oba** zámky (`locks.hold("Bet365", "live")`, `("Bet365","prematch")`) a druhý
  receiver na tom istom stroji skončí `SystemExit` s PID držiteľa pred otvorením portu.
- `SIGTERM`/`SIGINT` zavrie HTTP server korektne (`stop_on_signals()` + `serve()` v `receiver.py`); obsluha
  signálov je nainštalovaná pred hlásením pripravenosti, takže stop hneď po štarte skončí kódom 0.
- Odmietnutie prístupu (`blocked` z rozšírenia, 401/403/429, challenge) zneplatní ceny a exportuje zdroje
  `prematch`/`live` ako `usable=false` s dôvodom `blocked`; ticho má vlastný dôvod `capture_silence`,
  ukončený zber (`stop` z `chrome.debugger.onDetach` alebo zavretej karty) vlastný dôvod `stop`.
- Adaptér bez `INGEST_REMOTE=bet365=…` zámerne zlyhá (`SystemExit`), takže sa nepoužije neoverený
  localhost receiver. So serverovým `INGEST_REMOTE=bet365=http://127.0.0.1:8771` testy prechádzajú.
- Automat Bet365 (`sites:["bet365"]`, `standalone:true`) plán servera nepotrebuje; jeho DOM riadky idú do
  brány `8780` iba ako `telemetry.bet365_dom` a nikdy sa necenia. Odmietnutie DOM cesty uloží brána trvalo
  (`plan.disabled`), takže automat Bet365 ďalej nič nenavštevuje.

**Live-noverené na serveri:** Xvfb `:91` + Chromium s `--load-extension` v stabilnom adresári, výpočet
extension ID na Debian Chrome, manuálne prihlásenie cez VNC, skutočný príjem Zap rámcov z produkčného
Bet365 a dlhodobá kapacita. Offline testy tieto podmienky nenahrádzajú.

**Doména automatu a auto režim:** Zap rozšírenie prijíma iba stránku `https://www.bet365.com`
(`allowedPage()` v `chrome_extension/background.js`) a WS `premws-*.365lpodds.com`, kým automat mal
`ORIGIN` napevno `https://www.365365104.com` (`tools/bet365-cdp/core.mjs`). To rieši lead cez
`SUREBET_BET365_ORIGIN` (povolené len hosty z `HOSTS`); server nastaví `https://www.bet365.com`, takže
karty automatu prejdú `allowedPage()`. Bez tejto premennej treba v profile samostatnú kartu na
`www.bet365.com` a zber nie je autonómny.

Rozšírenie má **opt-in auto režim** (`chrome.storage.local.auto`, checkbox v popupe): pri štarte workera
prejde otvorené karty a ďalej sa pripája na `chrome.tabs.onCreated`/`onUpdated`. Po `401/403/429` alebo
`blocked` sa dôvod uloží do `chrome.storage.local.autoBlock` a auto režim sa znova nepripája (ani na nových
kartách, ani po reštarte), kým ho operátor v popupe nevypne a nezapne. Vypnutie auto režimu odpojí všetky
auto karty. Blokácia aj ručné vypnutie karty platia **skôr, než sa čokoľvek čaká** (`chrome.debugger.detach`),
a `attach` po dokončení znova overí blokáciu, takže karta, ktorá sa pripájala práve v okamihu blokácie,
sa hneď odpojí a nespustí `Network.enable`. Toto správanie pokrýva `chrome_extension/test-auto.mjs`
(atrapa `chrome` API, bez prehliadača; testy s visiacim `attach`/`detach`).

**Súbeh debuggerov je offline overený** (`e2e_capture.py`, reálny Chrome for Testing 149): `chrome.debugger`
rozšírenia a externý CDP klient na tej istej karte fungujú **súčasne** – `chrome.debugger.attach` uspeje aj
vtedy, keď kartu už drží cudzí CDP klient, `Page.navigate`/`Runtime.evaluate` prechádzajú bez chýb a po
`about:blank` sa rozšírenie pripojí znova. Harness zapína auto režim cez CDP, overuje príjem reálnych Zap
rámcov do `/odds/v1`, trvalú blokáciu po 403 a to, že sa auto režim potom znova nepripojí. Ostáva
**live-noverené**: (b) skutočné `Network.getResponseBody` pre Zap rámy na `www.bet365.com`; (c) správanie po
reálnej blokácii od Bet365; (d) recyklácia kariet automatu (`recycle_min`, `gc_every`) so zapnutým auto
režimom; (e) spoločný beh s automatom `main.mjs` na `127.0.0.1:9222` nad skutočnou stránkou. Offline testy
tieto podmienky nenahrádzajú.

Dve úskalia mock prostredia, ktoré harness doložil: `MAP *` prepričuje aj IP literál, takže bez
`EXCLUDE 127.0.0.1` by rozšírenie posielalo dávky na mock namiesto receivera; a `Network.loadingFinished`
dostane debugger až vtedy, keď stránka telo odpovede prečíta.

Na strane receivera ukončený zber (`stop`/`blocked`) **uvoľní kontext karty** (`HubSource.views`), takže
recyklácia kariet nevyčerpá limit 32 kontextov; stop sa objaví v `/status.finished[]`, export dostane
záverečnú prázdnu dávku (`removed` + `usable=false` s dôvodom) a po `EXPORT_GRACE` (30 s) zdroj zmizne
z `/odds/v1/sources`. Oneskorená správa uvoľneného zberu (`stop`/`start`/`ws`/`http` s časom `<=` koniec)
kontext neobnoví a nič nevyexportuje. Pokrývajú `test_access_denial_marks_sources_unusable_with_explicit_reason`,
`test_recycled_tabs_do_not_exhaust_capture_contexts` a `test_late_message_of_released_capture_cannot_resurrect_or_export_it`.

## Kompatibilita s inšpektorom kurzov

Offline gate, bez prevádzky k Bet365 a bez PulseScore:
`venv/bin/python .omp/skills/bookmaker-integration/scripts/check_inspector.py bet365 --root . --inspector .`
(worktree W). Návrat 0, `OK: bet365 passes the Odds Inspector compatibility check (contract + inspector E2E, W)`.
Aktuálny výstup:

```
note: identity Bet365 family=Bet365
note: live: 386 fixtures, 423 markets (423 unclassified) lossless over /odds/v1
note: prematch: 93 fixtures, 385 markets (385 unclassified) lossless over /odds/v1
note: bridge.export gave no quotes for the recordings (no classified market with a known sport?)
note: contract: no-op delta empty, duplicate/out-of-order ignored, gap -> unusable -> snapshot, restart -> snapshot, suspended/unusable excluded from arbitrage
note: burst: 40 rounds x 475 fixtures settled in 0.5 s
note: inspector E2E: tab/family/sources/tree/event (10 markets, 10 unclassified) ok; price move, suspend, reopen, redefine, stale, removal, unusable, burst, outage, collector restart, inspector restart with history, 0 outbound connections
```

Časy záznamov sa posunuli na „teraz“ a ceny menili deterministicky: ide o dôkaz kompatibility kontraktu
a Inspectoru, nie o živé ceny Bet365. `bridge.export gave no quotes` je očakávané – všetkých 808 trhov
finálneho replayu je neklasifikovaných. PM potvrdenie experimentálnej fixture overuje existujúci
`test_real_engine_valid_arbitrage_and_nonstandard_lookalike`, nie reálny web. Živý Bet365 v inšpektore
**nebol** spustený.

| # | Požiadavka | Stav a dôkaz |
|---|---|---|
| 1 | Karta sa objaví sama; `INFO.bookmaker` jedinečný, `INFO.family` = spoločnosť | overené: E2E tab + family (`Bet365`/`Bet365`) |
| 2 | PREMATCH a LIVE ako samostatné zdroje; blokovaný/nedostupný režim hlásený, nie prázdny a zelený | overené: oba zdroje v E2E; odmietnutie prístupu → `usable=false` s dôvodom `blocked` (`tests_hub.py::test_access_denial_marks_sources_unusable_with_explicit_reason`), ticho → `capture_silence` |
| 3 | Športy, súťaže, zápasy, trhy, výbery, ceny, natívne ID, `extra`, `url` iba zo zdroja | overené: kontrakt bezstratovo (počty vyššie) + E2E strom/detail; natívne PA/CO ID v `extra` (`tests.py::test_recorded_contract_and_native_offer_retention`) |
| 4 | Pokrytie deklarované/čakajúce/úplné a `Health` po zdrojoch | overené: katalóg deklaruje 33 položiek, `complete=None` + `gaps` (`tests.py::test_catalogue_declaration_is_not_collected_completeness`); úplnosť živého webu neoverená |
| 5 | Snímka → delty → epocha/seq → resync | overené: kontrakt (medzera → nepoužiteľný → snímka, reštart → snímka) + E2E výpadok/reštart; natívne F na novom sockete (`tests_hub.py`, `tests_zap.py::test_gap_requires_new_snapshot…`) |
| 6 | Pohyb ceny s predchádzajúcou/aktuálnou hodnotou a časom; bez umelej zmeny | overené offline: no-op delta prázdna + E2E price move (syntetický); heartbeat/duplicita neobnovuje cenu (`tests_hub.py::test_heartbeat…`, `test_status_only_updates_do_not_renew_old_prices`); reálne LIVE delty z fixtures (`test_recorded_live_price_updates_reach_the_store`). Prirodzená PREMATCH `U` zo živého webu neoverená |
| 7 | Pozastavenie, znovuotvorenie, redefinícia, odstránenie, staroba ako samostatné stavy | overené E2E; natívne pozastavenie a ticho (`tests_hub.py`), výkop (`test_prematch_confirmation_cannot_outlive_kickoff`) |
| 8 | Stav hlásený zdrojom oddelený od odvodenej čerstvosti | overené: E2E stale vs. suspended/unusable; natívny limit 30 s a kontakt 15 s sú oddelené (`tests_hub.py::test_exported_source_deadline…`); cena bez adresy nestarne s cudzou aktualizáciou (`test_live_price_without_address_cannot_age_with_a_sibling_update`) |
| 9 | Nezávislé stávkovky a technické zdroje jednej rodiny oddelené | overené: E2E kontrolná stávkovka v tom istom exporte; rodina `Bet365` z `INFO.family` |
| 10 | Každý zozbieraný typ trhu zachovaný, neklasifikované s `note` | overené: kontrakt bezstratovo vrátane 808 neklasifikovaných trhov + `recorded_problems` |
| 11 | Trhy bez overeného vyhodnotenia nejdú do arbitráže | overené: kontrola mostu + E2E `key=null`; hokej, Enhanced, kombinácie a LIVE ostávajú bez `Semantics` |
| 12 | Samostatné pruhy a trvalá história | overené: E2E reštart inšpektora s históriou + pruh kontrolnej stávkovky |
| 13 | Inšpektor nespôsobí žiadnu požiadavku na stávkovku | overené: E2E 0 odchádzajúcich spojení; adaptér je pasívny `RemoteAdapter` nad receiverom, `surebet/inspector` nevolá `refresh`/`boost` |
| 14 | Veľký objem, prerušenia, reconnect bez stratených/vymyslených zmien | overené offline: burst 40 × 475 zápasov za 0,5 s + E2E burst/outage; obnova skutočného hokejového LIVE **neoverená** |
| 15 | Táto tabuľka a výstup skriptu sú vo VERIFICATION.md | overené: `check_integration.py bet365 --inspector .` → 0 |

## Neoverené predpoklady

- **Živá akvizícia a prirodzené PREMATCH U nie sú overené.** Potrebný je používateľom ručne spustený pasívny zber jednej verejnej karty: celý detail, vlastná PM zmena a nový kontrolný snapshot. U musí pochádzať zo správneho fyzického socketu; syntetický localhost test nie je tento dôkaz.
- **Úplnosť a kapacita webu nie sú zmerané.** Treba porovnať deklarovaný katalóg s otvorenými detailmi, vrátane lazily načítaných skupín. Neotvorené pohľady collector nezíska. Nastavené limity 30 s ceny a 15 s kontaktu nie sú meraním frekvencie bookmakerových zmien.
- **Hokejová sémantika nie je potvrdená pre konkrétne stĺpce.** K natívnemu typu/role treba pripojiť pravidlá vrátane predĺženia, nájazdov, regulácie a súťažných výnimiek. Pravidlá športu samy osebe nedokazujú význam nepomenovaného stĺpca.
- **Protokol neposkytol doloženú globálnu upstream sekvenciu.** Lokálne ACK/seq, fyzický socket, generácia, loss fence a časová expirácia chránia pozorovaný prenos; nepreukazujú nepozorovanú úplnosť celej služby.

## Obmedzenia a zostávajúca práca

**Integrácia je overená na záznamoch a localhost, nie ako ostrý nepretržitý zdroj zo živého webu.** Pasívny collector vyžaduje používateľom otvorené karty. Po prerušení alebo expirácii prestane poskytovať kurzy; neexistuje skrytý pollingový fallback ani automatické udržiavanie socketov.

Presný postup spustenia receivera, načítania rozšírenia a konfigurácie `BOOKMAKERS=bet365` / `INGEST_REMOTE=bet365=http://127.0.0.1:8771` je v [INTEGRATION.md](INTEGRATION.md). Zapnutie adaptéra selektívne nahradí PulseScore/DOM/extension vetvy rovnakej identity Bet365. Existujúce iné adaptéry v `BOOKMAKERS` zachovaj.

Ďalší krok: spustiť `python -m surebet.bookmakers.bet365.receiver`, v bežnom Chrome načítať `surebet/bookmakers/bet365/chrome_extension`, výslovne zapnúť vlastnú verejnú kartu a raz ju ručne obnoviť. Porovnať jej prirodzenú zmenu s `/status` a `python -m surebet.ingestion explain bet365 <id> --url http://127.0.0.1:8771`. `status` iba číta stavový súbor vytvorený scannerom; sám nepumpuje collector. Pri 401/403/429 alebo challenge ukonči zber tejto cesty.
