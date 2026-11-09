# Tipsport.sk LIVE – technické zistenia (chronologicky)

Každý záznam obsahuje: čo sa zistilo, zdroj, či ide o fakt alebo hypotézu, zmenu oproti predchádzajúcemu
stavu a dopad na implementáciu. Časy sú miestne (SEČ). Citlivé hodnoty sa nezapisujú. Nové zistenia
pridávaj na koniec.

Zdroje:
- **HAR tezt/asi**: záznamy prehliadača z 5. 11. 2026, očistené do `surebet/tipsport_feed/fixtures/`.
- **Záznam 1/2**: `python -m surebet.tipsport_feed.receiver --record` počas testu v bežnom Chrome 156
  s rozšírením 0.1.0 (5. 11. 2026 11:12–11:21). Výrez je v `fixtures/live_capture_2026-11-05.jsonl`.
- **E2E mock**: `python -m surebet.tipsport_feed.e2e` (Chrome for Testing 156 + `devmock.py`, bez Tipsportu).

---

### 1. Model snapshot + verzionované JSON Patch udalosti (HAR)
- **Zistenie:** REST snapshoty `{"patches":[{"version","value"}]}` pre entity (v10365) a kurzy (v10655).
  WebSocket udalosti `LE`/`LMEG` `{version, patch}` idú súvisle po 1 (LE 10366–10398, LMEG 10656–10687).
  Cesty sú pozície v poliach; server recykluje bunky (`replace …/oppId`) aj sloty zápasov (`replace /matches/91/id`).
- **Zdroj:** HAR tezt, `fixtures/updates_tezt.jsonl`, offline test `_test_replay_tezt`.
- **Typ:** potvrdený fakt (pre tento záznam).
- **Zmena:** východiskový stav.
- **Dopad:** parser páruje len cez `matchId`/`eventId`/`oppId` a kontroluje súvislosť verzií pre každý stream zvlášť.

### 2. Automatizovaný prehliadač dostáva HTTP 403 (prevzaté zo zadania)
- **Zistenie:** Playwright spúšťal samostatný automatizovaný Chrome, v ktorom API vracalo 403 a prihlásenie
  nefungovalo. V bežnom Chrome stránka funguje.
- **Zdroj:** používateľ (pred touto prácou); v tejto práci sa automatizovaný prístup k Tipsportu neskúšal.
- **Typ:** fakt podľa používateľa, tu neoverený.
- **Zmena:** –
- **Dopad:** živé dáta sa čítajú pasívne z karty bežného Chrome (rozšírenie), bez vlastných požiadaviek na Tipsport.

### 3. Rozšírenie v bežnom Chrome 156 číta REST aj WebSocket bez 403 (11:12)
- **Zistenie:** `chrome.debugger` + `Network.getResponseBody` vrátili telá `in-play/entities`,
  `in-play/event-groups/odds` a `event-groups/matches` (HTTP 200). `Network.webSocketFrameReceived` dodal
  rámce `LE`/`LMEG`/`LEDC`. Žiadna 403. Lišta „ladí tento prehliadač“ sa zobrazila. Fetch zo service workera
  rozšírenia na `http://127.0.0.1` prešiel bez zásahu CORS či Local Network Access.
- **Zdroj:** záznam 1; stav receivera CONNECTED, 152 zápasov, 905 príležitostí.
- **Typ:** potvrdený fakt.
- **Zmena:** predtým len offline fixtures, teraz živý prúd.
- **Dopad:** rozšírenie je funkčný zdroj; netreba Playwright ani prihlasovanie.

### 4. Snapshoty a odber namespace prichádzajú pri otvorení live zoznamu, nie pri otvorení WebSocketu
- **Zistenie:** WebSocket sa otvoril o 11:12:44.867, ale `40/LEIsk`, `40/LMEGIsk` a REST snapshoty prišli
  spolu o 11:12:52.96–53.04, keď sa zobrazil live zoznam. Na úvodnej stránke (`/`) LE/LMEG neprichádzali.
- **Zdroj:** záznam 1, správy #8–#17.
- **Typ:** fakt (časovanie). Že odber spúšťa komponent live zoznamu v SPA, je hypotéza.
- **Zmena:** HAR bol z detailu zápasu, kde zoznam už bol.
- **Dopad:** používateľ musí mať otvorenú live časť (`/live` alebo detail live zápasu), nie úvodnú stránku.

### 5. Verzie pokračujú súvisle od REST snapshotu
- **Zistenie:** entity v16147 → prvé LE v16148, kurzy v16500 → prvé LMEG v16501. Ďalej bez medzier
  (2 × 89 verzií vo výreze), približne 1 LE a 1 LMEG za sekundu. Engine.IO ping prichádza každých 25 s.
- **Zdroj:** záznam 1; test `tests_live._test_real_capture`.
- **Typ:** potvrdený fakt.
- **Zmena:** potvrdzuje model z HAR na živých dátach s inými (vyššími) verziami.
- **Dopad:** kontrola verzií je použiteľná na živom prúde; limit čerstvosti 45 s (ping + timeout) má rezervu.

### 6. Živý prúd používa JSON Patch operáciu `copy`
- **Zistenie:** `copy` z `…/eventGroups/2/label` (aj `longLabel`) v LMEG v16585, `copy …/streamType`
  v LE v16235 a v16306. V HAR fixtures `copy` nebol.
- **Zdroj:** záznam 1, záznam 2; stav receivera pred opravou: STALE „nepodporovaná operácia 'copy'“.
- **Typ:** potvrdený fakt.
- **Zmena:** podporované operácie add/remove/replace/move → pridaný `copy` (RFC 6902: hlboká kópia zo
  `from`, zápis ako pri `add`). `test` sa stále nevyskytol a odmieta sa.
- **Dopad:** pred opravou stav bezpečne prešiel do STALE a scanner nedostal kurzy. Po oprave sa celý
  záznam 1 (445 aktualizácií) aplikuje bez chýb. Pribudli offline test `copy` a regresný test zo skutočného výrezu.

### 7. Živý prúd mení aj ďalšie polia a štruktúry
- **Zistenie:** okrem HAR vzorov sa vyskytli `move` na `/sports/#` a `/competitions/#`, `add`/`remove`
  celých `/sports/#`, `replace /competitions/#/id` (recyklácia slotu súťaže), `add`/`remove`
  `…/cells/#` (zmena počtu buniek) a `replace /matches/#/superSportId`. Za ~10 min LMEG ~14 000 operácií.
- **Zdroj:** záznam 1 a 2 (štatistika operácií).
- **Typ:** potvrdený fakt.
- **Zmena:** širší rozsah zmien než v HAR.
- **Dopad:** parser to zvláda vďaka všeobecnému JSON Patch a indexácii cez ID; na vyhľadávanie podľa
  pozície sa nič nespolieha.

### 8. Po `LEDC` stránka znova stiahne katalóg trhov
- **Zistenie:** každé `LEDC` (`entityAddedOrRemoved`) nasledovalo do ~40 ms POST `event-groups/matches`.
- **Zdroj:** záznam 1 (#19 → #21, #39 → #41) a záznam 2 (opakovane).
- **Typ:** fakt (časovanie). Že `LEDC` je pokyn na obnovu zoznamu, je hypotéza.
- **Zmena:** v HAR len dva prípady, teraz opakovane potvrdené.
- **Dopad:** katalóg sa aktualizuje sám cez zachytené REST odpovede; `LEDC` parser ďalej ignoruje.

### 9. Obnovenie stránky: WS udalosť môže predbehnúť telo REST snapshotu
- **Zistenie:** po F5 (11:15:16) prišiel LMEG v16645 z nového socketu skôr, než rozšírenie odovzdalo telo
  snapshotu kurzov v16644. Stav sa aj tak obnovil bez medzery.
- **Zdroj:** záznam 1 (#371 vs. #374).
- **Typ:** potvrdený fakt.
- **Zmena:** potvrdené riziko, ktoré offline model len predpokladal.
- **Dopad:** odkladanie správ a ignorovanie snapshotu, ktorý nie je novší ako zdravý stav, sú nutné. Sú v `stream.py`.

### 10. Zatvorenie karty a znovuotvorenie
- **Zistenie:** zatvorenie karty dalo `detached` (`target_closed`). Rozšírenie sa za ~3,6 s pripojilo
  k novej karte skôr, než stránka stiahla snapshoty (entity v16304, kurzy v16658). Pri prehratí záznamu 1
  opraveným kódom nasledovali aktualizácie bez medzery a bez chyby. Naživo bol vtedy stav STALE už pre
  chýbajúci `copy` (záznam 6).
- **Zdroj:** záznam 1 (#390–#401); prehratie celého záznamu 1 cez `LiveReceiver` (445 aktualizácií applied).
- **Typ:** potvrdený fakt (pre túto rýchlosť načítania stránky).
- **Zmena:** –
- **Dopad:** automatická obnova po zatvorení karty funguje bez F5. Pri rýchlejšom načítaní môže prvý
  snapshot uniknúť, vtedy pomôže F5 (known-issues).

### 11. Prerušenie relácie debuggera s reálnou stratou verzií a samoopravou
- **Zistenie:** o 11:19:20 prišlo `detached` (`target_closed`) na tej istej karte. Rozšírenie sa za 1,3 s
  znova pripojilo. Medzitým sa stratili LE 16532–16534 a LMEG 16889–16891. Receiver ich nahlásil ako
  stratené verzie, stav STALE. Snapshot, ktorý stránka hneď stiahla (entity v16535, kurzy v16891),
  obnovil stav na CONNECTED.
- **Zdroj:** záznam 2 (#949–#960); `lost_versions` v `/status`.
- **Typ:** fakt. Príčina `target_closed` (pravdepodobne výmena procesu stránky pri načítaní) je hypotéza.
- **Zmena:** detekcia chýbajúcej verzie a resync sú overené aj na reálnej stránke, nielen v teste.
- **Dopad:** žiadny; potvrdzuje návrh.

### 12. Reštart receivera
- **Zistenie:** po reštarte receivera (11:17:51) rozšírenie pokračovalo v posielaní. Stav bol STALE
  (bez snapshotu), kým používateľ nestlačil F5 (11:18:16). Potom CONNECTED.
- **Zdroj:** záznam 2.
- **Typ:** potvrdený fakt.
- **Zmena:** –
- **Dopad:** obnova po reštarte potrebuje nový snapshot zo stránky (F5, tlačidlo v popupe alebo auto-resync).

### 13. Normalizované kurzy zodpovedajú zobrazeným
- **Zistenie:** používateľ porovnal stránku `http://127.0.0.1:8765/odds` so zobrazením Tipsportu
  na aspoň 3 zápasoch. Kurzy sa zhodovali.
- **Zdroj:** potvrdenie používateľa 5. 11. 2026 ~11:20.
- **Typ:** fakt (vizuálna kontrola, nie automatický test).
- **Zmena:** –
- **Dopad:** mapovanie bunka → príležitosť → zápas je správne aspoň pre hlavný trh „Zápas“.

### 14. Provider scannera na živých dátach
- **Zistenie:** `TipsportSKLive.fetch()` vrátil 95 udalostí (tenis 69, stolný tenis 12, esporty 6,
  futbal 5, basketbal 2, hokej 1). Trhy: `h2h` 92, `h2h_regtime` 3, futbalové `totals_X.5` 5.
  Vek kurzov 0,4 s. V rámci jednej stávkovky 0 surebetov.
- **Zdroj:** smoke test proti bežiacemu receiveru počas záznamu 2.
- **Typ:** potvrdený fakt.
- **Zmena:** –
- **Dopad:** scanner môže použiť `TIPSPORT_SK_LIVE=1`; skutočný LIVE surebet s inou stávkovkou zatiaľ nebol pozorovaný.

### 15. E2E proti napodobenine (bez Tipsportu)
- **Zistenie:** v Chrome for Testing 156 prešlo 10 scenárov: snapshot + aktualizácie, filtrovanie
  (`sid`, tokeny, session namespace, tikety ani nesúvisiace REST sa neposlali), chýbajúca verzia →
  auto-resync, výpadok WebSocketu, ticho > limit, F5, zatvorenie karty, reštart receivera a zhoda kurzov so serverom.
- **Zdroj:** `python -m surebet.tipsport_feed.e2e`.
- **Typ:** fakt pre napodobeninu. Na reálnom Tipsporte sa výpadok siete netestoval.
- **Zmena:** –
- **Dopad:** logika rozšírenia je overená end-to-end. Sieťový výpadok na reálnej stránke ostáva v known-issues.

### 16. robots.txt a obchodné podmienky
- **Zistenie:** `https://www.tipsport.sk/robots.txt` zakazuje `/mobile`, `/old`, `/ui`, `/moj-ucet`, …,
  nie `/rest/` ani `/live`. Znenie VOP o automatizovanom získavaní údajov sa nepodarilo overiť
  (odkaz na VOP podľa vyhľadávania vracal 404).
- **Zdroj:** `read` robots.txt, webové vyhľadávanie 5. 11. 2026.
- **Typ:** fakt (robots.txt); súlad s VOP neoverený.
- **Zmena:** –
- **Dopad:** riziko je v known-issues; riešenie nerobí vlastné požiadavky a nič neobchádza.

### 17. Stabilita počas ~10 minút živej prevádzky
- **Zistenie:** od reštartu receivera s podporou `copy` (11:17:51) do 11:28 prišlo 1236 aktualizácií LE/LMEG.
  Z nich 1184 sa aplikovalo, 50 sa odložilo a doplnilo po snapshote a 2 boli medzery zo záznamu 11 (opravené).
  Žiadny neplatný patch. Stav ostal CONNECTED (LE v17060, LMEG v17424, vek dát < 0,1 s, 148 zápasov,
  883 príležitostí).
- **Zdroj:** `GET /status` bežiaceho receivera, 5. 11. 2026 11:28.
- **Typ:** potvrdený fakt.
- **Zmena:** –
- **Dopad:** po pridaní `copy` je živý prúd spracovateľný bez zásahu; dlhodobý beh (hodiny) ešte nie je overený.

### 18. Nečitateľný relevantný rámec musí zneplatniť feed
- **Zistenie:** po CONNECTED neplatný JSON rámec LMEG a následný ping pôvodne nechali `usable: true`
  a 579 dostupných príležitostí, hoci sa jedna správa nedala spracovať.
- **Zdroj:** reprodukcia cez bežiace vlákno `LiveReceiver`; red → green regresia
  `_test_malformed_frame_requires_snapshot`.
- **Typ:** potvrdená chyba a oprava v lokálnom teste; taký rámec nebol na Tipsporte pozorovaný.
- **Zmena:** `frame_error` už nielen loguje, ale zneplatní oba streamy a vyžiada nové snímky.
- **Dopad:** ping nemôže potvrdiť kurzy po nečitateľnej aktualizácii.

### 19. Oneskorený snapshot nesmie opraviť chybu novšej verzie
- **Zistenie:** po neplatnom LMEG v10688 dobehnutý REST v10655 pôvodne obnovil CONNECTED a vrátil stav
  späť z v10687 na v10655. Rovnaký problém mal snapshot rovnakej verzie zachytený pred stratou `seq`.
- **Zdroj:** priama reprodukcia `LiveReceiver`; red → green rozšírené `_test_versions` a
  `_test_socket_and_snapshot_generations`.
- **Typ:** potvrdený fakt pre syntetické poradie správ; reálne predbehnutie REST bolo pozorované v zázname 9.
- **Zmena:** snapshot nesmie ísť pod poslednú aplikovanú ani známu neprehrateľnú verziu. Receiver
  pred parserom odmietne snímky s časom zachytenia spred straty aktuálnosti.
- **Dopad:** stará odpoveď už nezmaže stale. Čerstvý snapshot rovnakej verzie ostáva prípustný pri obnove.

### 20. Sockety sa môžu prekrývať; potvrdenie patrí konkrétnemu spojeniu
- **Zistenie:** reálna fixture má otvorenie nového socketu pred zatvorením starého. V syntetickom teste
  staré LE/LMEG po otvorení nového socketu pôvodne potvrdili nové spojenie; starý ping dokonca omladil jeho čas.
- **Zdroj:** `fixtures/live_capture_2026-11-05.jsonl`, riadky 8–9; red → green
  `_test_socket_and_snapshot_generations`.
- **Typ:** prekrytie je reálny fakt; chybné potvrdenie je potvrdené lokálnou reprodukciou, nie pozorovaná reálna strata.
- **Zmena:** `FeedMessage.socket_id` zachová CDP requestId. `follow(..., accept_item=...)` dovolí receiveru
  odmietnuť opustený transport ešte pred parserom; odmietajú sa aj jeho pingy a riadiace správy.
- **Dopad:** starý socket nepotvrdí kontinuitu nového.

### 21. Odchádzajúce odhlásenie namespace je relevantný bezpečný riadiaci údaj
- **Zistenie:** klient môže poslať `41/LEIsk,` a `41/LMEGIsk,` bez prijatej odpovede 41; Engine.IO
  pritom ďalej pingá. Pôvodný filter iba prijatých rámcov v E2E nechal CONNECTED so zastavenými aktualizáciami.
- **Zdroj:** red → green E2E `/control/unsubscribe` v Chrome for Testing; mock neposiela spätné 41.
- **Typ:** potvrdený fakt pre protokolový scenár. Konkrétne odhlásenie pri SPA kliknutí na Tipsporte nebolo overené.
- **Zmena:** od 0.1.2 rozšírenie sleduje aj `Network.webSocketFrameSent`, ale odovzdá iba názov
  odhláseného live namespace (`ws_ns_closed`, `direction: sent`), nie telo odchádzajúcej komunikácie.
- **Dopad:** stav je STALE aj pri pokračujúcich pingoch; voliteľný auto-resync ho v E2E obnovil.

### 22. Nepodporovaná binárna live udalosť sa nesmie ticho zahodiť
- **Zistenie:** hlavičku `451-/LMEGIsk,...` pôvodný filter iba zahodil. Parserový reject 45/46 sa
  nevyvolal a E2E zostalo CONNECTED pri zastavených LE/LMEG a živých pingoch.
- **Zdroj:** red → green E2E `/control/binary`; kontrola, že testovací citlivý payload nie je v zázname receivera.
- **Typ:** potvrdené lokálnym testom; binárny live rámec na Tipsporte nebol pozorovaný.
- **Zmena:** od 0.1.2 relevantná binárna hlavička odošle iba sanitizovaný `frame_error` bez payloadu.
- **Dopad:** celý stav prejde do STALE a v E2E sa obnovil novým snapshotom. Binárne prílohy sa nedekódujú.

### 23. Skrátené oppName strácajú identitu hráčov
- **Zistenie:** zápas 8733746 má `nameFull` „Hořejší Miroslav - Koldas Tomáš“, ale `oppName` iba
  „Hořejší“/„Koldas“. Provider pôvodne zahodil krstné mená, čím zvýšil riziko zámeny hráčov v matcheri.
- **Zdroj:** fixture a priama reprodukcia `parse_snapshot`; red → green `_test_provider_identity`.
- **Typ:** potvrdený fakt. Skutočný falošný surebet z tejto zámeny nebol pozorovaný.
- **Zmena:** jednoznačne rozdelený `nameFull` má prednosť; výbery slúžia ako fallback.
- **Dopad:** scanner zachová úplnú identitu a poradie účastníkov.

### 24. Alias športu table-tennis musí fungovať aj v priamom SK feede
- **Zistenie:** existujúci WS zdroj akceptuje `table-tennis`; SK provider pre rovnaké dáta vrátil
  15 udalostí s `tabletennis`, ale 0 s `table-tennis`.
- **Zdroj:** `providers/live_ws.py` mapy WS_SPORT/INTERNAL; reprodukcia a regresia `_test_provider_identity`.
- **Typ:** potvrdený fakt v offline dátach.
- **Zmena:** SK provider normalizuje alias pred filtrovaním.
- **Dopad:** existujúce `LIVE_SPORTS` nastavenie potichu nevypne stolný tenis.

### 25. Nepotvrdené totals sa nesmú porovnávať ako isté 90-minútové trhy
- **Zistenie:** znamienka futbalových totals sú doložené názvami Menej/Viac, nie však pravidlo
  90 min verzus predĺženie pre tento endpoint. Pôvodné vystavenie `totals_X.5` v scanneri bolo predčasné.
- **Zdroj:** fixtures, review integračného kontraktu a doterajší neoverený predpoklad v known-issues.
- **Typ:** časové vyhodnotenie ostáva hypotéza; odstránenie mapovania je konzervatívne rozhodnutie.
- **Zmena:** provider posiela iba `h2h`/`h2h_regtime`; parser a `/odds` totals zachovávajú.
- **Dopad:** neisté pravidlá nevytvoria zdanlivú arbitráž. Širšie mapovanie potrebuje potvrdenie pravidiel.

### 26. Finálna verzia 0.1.2 prijíma reálne aktuálne dáta
- **Zistenie:** po reštarte receivera a používateľovom obnovení rozšírenia aj karty prišli nové snapshoty
  a súvislé LE/LMEG. O 12:01:50 bol stav CONNECTED, 164 zápasov, 1038 príležitostí (966 dostupných),
  LE v19019, LMEG v19402, vek dát 0,772 s, bez chýbajúcich verzií. Historická chyba v zozname je
  oznámenie manuálneho reštartu rozšírenia, nie chyba patchu.
- **Zdroj:** záznam 3 (`--record /tmp/tipsport-live-capture-3.jsonl`), `GET /status`, extension.version 0.1.2,
  potvrdenie používateľa „Obnovené“. Následný smoke `TipsportSKLive.fetch()` dal 92 udalostí, 193 kurzov,
  87 trhov h2h a 5 h2h_regtime, vek najstaršieho 0,654 s; alias table-tennis vrátil 12 udalostí.
- **Typ:** potvrdený fakt pre bežný Chrome a reálnu stránku.
- **Zmena:** snapshoty, priebežné dáta a provider sú overené aj po bezpečnostných opravách 0.1.2.
- **Dopad:** funkčnosť živého feedu nie je odvodená len z replay/E2E. Výpadok Wi-Fi, konkrétne SPA
  odhlásenie, binárny rámec a auto-resync na reálnej stránke zostávajú neoverené.

### 27. Sekcia LIVE zahŕňa aj ešte nezačaté zápasy
- **Zistenie:** napríklad 8659543 (Sydney Olympic FC – Oakleigh Cannons) a 8736531 majú v počiatočnej
  fixture `notStarted: true` a stav „Za okamih“. Provider ich napriek tomu pôvodne vytvoril ako `live=True`.
- **Zdroj:** `entities_snapshot.json`; red → green regresia `_test_provider_mapping` overuje vylúčenie
  pred začiatkom a sprístupnenie po LE zmene `notStarted` na false. Smoke na reálnom receiveri našiel
  29 ešte nezačatých zápasov v normalizovanom feede a 0 z nich v scanneri; provider vrátil 82 začatých udalostí.
- **Typ:** prítomnosť ešte nezačatých zápasov a ich pôvodné chybné zaradenie sú potvrdené fakty.
  Skutočný falošný surebet z pomiešania fáz zápasu nebol pozorovaný.
- **Zmena:** provider vyžaduje explicitné `not_started: false`; nezačaté, neznáme a ukončené zápasy vynechá.
- **Dopad:** dostupný predzápasový kurz zo sekcie LIVE sa nepovažuje za už živý. Parser a `/odds`
  pôvodné dáta zachovávajú; rozšírenie, receiver a návod na spustenie sa nemenia.

### 28. PRE-MATCH navigácia je dostupná ako štruktúrovaný REST strom
- **Zistenie:** očistená odpoveď `GET /rest/offer/v6/sports` obsahuje pod `data` uzly
  `ROOT`, `SELECTION`, `CATEGORY`, `SUPERSPORT`, `SPORT` a `COMPETITION`. Rodičovstvo
  určuje vnorenie `children`. URL sú prítomné pri všetkých hlavných športoch,
  podkategóriách a súťažiach, aj keď používateľov DOM výpis uvádzal `url: null`.
  V tejto snímke sa podpísaná číselná prípona ich URL zhoduje s príslušným `id`;
  `SPORT:-1` má cestu končiacu `--1`. Holé ID nie je globálne jedinečné:
  `COMPETITION:40` a `SUPERSPORT:40` označujú odlišné entity.
- **Zdroj:** offline prechod celého `assets/tipsport_prematch_fixtures/sports_tree_snapshot.json`,
  metadáta zachytenia a používateľovo pozorovanie `data-atid`; podrobná analýza
  a rozsah overenia sú v [tipsport-prematch-discovery.md](tipsport-prematch-discovery.md).
- **Typ:** potvrdené vlastnosti zachytenej REST snímky, nie univerzálny kontrakt routera.
- **Zmena:** objavovanie nemusí vychádzať z pevného zoznamu športov ani z DOM.
  Implementácia predzápasového feedu tým ešte nevznikla.
- **Dopad:** používať typované identity a vrátené URL, zachovať záporné ID a odlišovať
  `competitionId` od `competitionAnnualId`. Navigačný strom nie je dôkazom úplnosti kurzov.

### 29. Endpoint bežnej ponuky športu a súťaže zostáva neoverený
- **Zistenie:** dodaný prematch záznam obsahuje iba REST strom a TOP_MATCHES.
  Existujúci `providers/tipsport.py` implementuje `POST /rest/offer/v2/offer`,
  ale jeho aktuálna požiadavka ani odpoveď v zázname nie sú. Zachytené verejné skripty
  neobsahujú referenciu na túto schému. TOP odpoveď neobsahuje detailné `eventTables`;
  ukážky `UO` patria inému live zápasu. Úplnosť zoznamov, trhov a aktualizácií preto
  nemožno potvrdiť.
- **Zdroj:** `assets/tipsport_prematch_fixtures/README.md`, `snapshot_times.json`,
  cielená offline kontrola športových odpovedí a verejných skriptov pôvodného HAR,
  aktuálny kód `providers/tipsport.py`.
- **Typ:** neprítomnosť dôkazu v týchto podkladoch je potvrdená; použitie `v2/offer`
  dnešnými športovými/súťažnými stránkami je hypotéza.
- **Zmena:** oddelené pozorované schémy od historického klienta a návrhu rozšírenia.
- **Dopad:** najprv zachytiť bežnú ponuku, stránkovanie a detail s aktualizáciou rovnakého
  výberu; nedopĺňať odhadnuté endpointy, filtre ani potvrdenie čerstvosti.

### 30. Hádzaná potvrdila ponuku športu/súťaže a REST detail s ďalšími trhmi
- **Zistenie:** nový manuálny záznam obsahuje `POST /rest/offer/v2/offer?limit=75`
  s `type=SUPERSPORT, id=20` a s `type=COMPETITION, id=6021` / `id=9703`.
  Súťažný filter teda v týchto požiadavkách používa `competitionId`, nie ID ročníka.
  Odpovede obsahujú `offerSuperSports[].tabs[].offerCompetitionAnnuals[].matches[]`,
  `pagination`, `matchesHash` a `incrementalOffer`. Iba záložka Zápas má načítané zápasy;
  zoznam názvov ostatných záložiek nie je zoznam ich kurzov.
- **Zistenie detailu:** `GET /rest/offer/v3/matches/8424987` obsahuje `match.eventTables`
  a `eventTableGroups`. Cesta k výberom je `eventTables[].boxes[].cells[]`;
  identita je `eventId` a `id` výberu, dostupnosť v snímke označuje `active`.
  Polčasy, tímové góly a ostatné tabuľky nesmú splynúť s hlavným výsledkom.
- **Zdroj:** `assets/tipsport_prematch_hadzana_fixtures/README.md`,
  `request_observations.json`, tri `offers/*.json` a `match_detail_8424987.json`;
  používateľov manuálny záznam 5. 11. 2026 13:59:59–14:00:23 UTC.
- **Typ:** potvrdené REST schémy tejto hádzanárskej ponuky. Odpovede s `withLive=true`,
  `page=1` a `nextPage=false` nedokazujú výlučne predzápasovú fázu, všeobecné
  správanie ďalších stránok ani úplnosť všetkých trhov.
- **Zmena:** nahrádza hypotézu o endpointoch zo záznamu 29 konkrétnymi odpoveďami.
  `prematch-stats` a `community-stats` nie sú ďalším kurzovým feedom.
- **Dopad:** možno implementovať pasívne čítanie REST snímok vrátane vybraného detailu.
  `websocket_observations.json` však neobsahuje prijatú zmenu predzápasového kurzu:
  z pingov ani zo živého spojenia nemožno vyrobiť potvrdenie jeho aktuálnosti.

### 31. Pasívny zber 0.2.0: súbežné karty a detail overené bez skutočného Tipsportu
- **Zistenie:** implementovaný `PrematchFeed` číta dynamický katalóg, pozorované TOP/offer
  snímky a natívne detailné tabuľky. Uchováva aj `boxes[].name`, napr. „28 a viac gólov“
  a názvy tímov pri tímových totals. Poškodené `oppRows` odmietne bez prepísania dobrej snímky.
  Katalóg nemení časy kurzov; všetky predzápasové výbery zostávajú `available: false`.
- **Zistenie izolácie:** protokol 2 oddeľuje kartu a generáciu; detail sa pridáva explicitne.
  STARÁ odpoveď bez pôvodných request metadát, opustená generácia ani potvrdenie inej karty
  nesmú oživiť dáta. Opakovaný výpadok vlastného kontaktu opakovane zneplatní aj obnovený LIVE.
  Pri LIVE SPA navigácii sa zachová cache, nie dôvera: vyžaduje sa nové potvrdenie oboch streamov.
- **Zdroj:** offline testy `tests_prematch.py` a `tests_hub.py`, red → green regresie,
  `python -m surebet.tipsport_feed.e2e` v Chrome for Testing proti localhost napodobenine.
  E2E prešlo cez skutočné DOM tlačidlá popupu: súbeh LIVE/prehľad/šport/detaily, ignorovanie
  nevybraného detailu, pridanie ďalšieho detailu s 404, odhlásenie bez výpadku ostatných,
  dobehnuté odpovede až po novej navigácii, reštart receivera a kontrolu súkromných markerov.
  Načítanie snímok a vyhľadávanie v `/prematch` boli overené aj vo vizuálnom prehliadači:
  vybraný zápas poskytol 14 natívnych trhov so 40 výbermi vrátane podmienok.
- **Typ:** potvrdená funkčnosť nad zachytenými REST dátami a lokálnou napodobeninou.
  Verzia 0.2.0 ešte nebola v tejto práci použitá proti skutočnému Tipsportu.
- **Zmena:** používateľ môže sledovať prehľady a vybrané detaily súčasne.
  Po aktualizácii musí reštartovať receiver aj obnoviť rozšírenie kvôli zmene protokolu.
- **Dopad:** predzápasový prehľad je použiteľný ako prehliadač zachytených snímok, nie realtime
  podklad na arbitráž. Predzápasové aktualizácie, fáza a všeobecná úplnosť zostávajú neoverené.

### 32. Skutočné `/kurzy` prijíma snímky; popup zamieňal LIVE stav s celkovým spojením
- **Zistenie:** používateľov screenshot z bežného Chrome ukazuje sledovanú ponuku
  `/kurzy`, generáciu 2, prázdnu odosielaciu frontu a odpoveď receivera SNAPSHOT_ONLY:
  26 zápasov, 52 trhov a 130 výberov. Súčasne popup zobrazoval všeobecný červený
  DISCONNECTED a „rozšírenie sa neozvalo“, prevzaté z nesledovanej LIVE vetvy.
  Tento dôvod preto neopisoval kontakt fungujúceho predzápasového zdroja.
- **Zdroj:** používateľov manuálny screenshot 5. 11. 2026; následný smoke test
  skutočného popupu v Chrome for Testing proti localhost napodobenine.
  Overené stavy: iba predzápasová karta, sledovaná LIVE karta bez WebSocketu,
  zatvorenie LIVE karty a súbeh potvrdeného LIVE s predzápasovou kartou.
- **Typ:** potvrdené prijatie REST snímky zo skutočnej hlavnej ponuky `/kurzy`.
  Aktualizované zobrazenie popupu je overené lokálne; prijatie snímky nedokazuje
  úplnosť športov, súťaží a trhov, fázu zápasov ani priebežné zmeny predzápasových kurzov.
- **Zmena:** popup zobrazuje kontakt rozšírenia samostatne, počítadlá a dôvody označuje
  ako LIVE. Bez sledovaného LIVE zdroja uvádza „nesleduje sa“ a nezobrazuje jeho
  náhradný dôvod výpadku. Pri skutočne sledovanom LIVE zdroji výpadok neskrýva.
- **Dopad:** fungujúca predzápasová snímka sa nezamieňa s nefunkčným receiverom.
  JSON `/status`, bezpečnostné pravidlá, `usable` a scanner sa nemenia.

### 33. Športová karta miešala TOP a ponuku bez rozlíšenia REST pôvodu
- **Zistenie používateľa:** karta `/kurzy/florbal-14` bola sledovaná, mala 3 zachytené REST
  odpovede a súhrn 38 zápasov / 72 trhov / 178 výberov. Prehľad začínal futbalom a ako zdroj
  uvádzal len florbalovú adresu karty. Log striedal počty 30, 8 a 38.
  Receiver bol ukončený bez `--record`; samotné telá týchto odpovedí nie sú k dispozícii.
- **Zistenie kódu a fixtures:** parser zachovával TOP aj športovú ponuku, ale pri víťaznom
  trhu sa strácalo označenie konkrétnej REST odpovede. Prehľad triedil podľa ID zápasu.
  Dodané očistené dáta hádzanej obsahujú 21 zápasov v `offer` a 29 v `top`; ich zlúčenie
  dáva 50 zápasov, vrátane 24 futbalových, 3 hokejových a 2 tenisových z TOP.
  Adresa otvorenej športovej karty preto nie je identita športu všetkých zachytených kurzov.
- **Zdroj:** používateľov screenshot a log 5. 11. 2026 okolo 22:23; `prematch.py`,
  `hub.py`, `receiver.py` a balíkové fixtures `offers/supersport_20.json` / `top_matches_context.json`.
- **Typ:** miešanie a strata REST pôvodu sú potvrdené kódom a lokálnym behom nad zachytenými
  dátami. Výklad najnovších 38 zápasov ako 30 TOP + 8 florbalových zostáva hypotéza,
  kým nebude dostupná ich odpoveď; nová kontrola nepotvrdzuje úplnosť skutočného florbalu.
- **Zmena:** každý trh nesie pôvod svojej víťaznej snímky (`top` / `offer` / `detail`,
  REST cesta, natívny rozsah, stránka, čas a karta). TOP zo zvolenej detailovej karty nemá
  prednosť skutočného detailu. Prehľad uvádza rozsah každej odpovede, ponuky zobrazuje pred
  TOP a ponúka filter športu odvodený z prijatých dát. Pri samotnom TOP výslovne upozorní,
  že samostatná športová ponuka nebola zachytená. Pri výpadku skryje aj staré športové počty.
- **Overenie:** nové regresie RED → GREEN pokrývajú pôvod pri prepisovaní cien, staré odpovede,
  nemennosť cache a prednosť skutočného detailu. Existujúce E2E rozšírenia prešlo proti localhost.
  Skutočný `/prematch` v Chrome overil zdroje, poradie, športový aj textový filter, obnovu možností,
  samotný TOP, chýbajúcu aj platnú prázdnu ponuku, detailové podmienky a výpadok/obnovu spojenia
  so zachovaním vybraného športu. Skutočný Tipsport nebol automatizovane otvorený.
- **Dopad:** používateľ vie odlíšiť zachytenú športovú ponuku od doplnkového TOP; ak ponuka
  chýba, nie je nahradená tvrdením o kompletnom pokrytí. Realtime kontinuita, fáza a scanner
  zostávajú nezmenené: predzápasové snímky nie sú použiteľné na arbitráž.

### 34. Reálny záznam potvrdil riedke ešportové bunky a neodoslané detailové podstránky
- **Zistenie:** záznam z 5. 11. 2026 22:56–22:59 obsahuje 29 filtrovaných REST odpovedí.
  Florbalová ponuka má 8 zápasov, 16 trhov a 40 skutočných výberov. Ešportová odpoveď
  prišla s HTTP 200, ale `oppsTab` obsahuje 153 hodnôt `null` medzi 107 objektmi.
  Parser ich nesprávne považoval za poškodenie celej odpovede.
- **Potvrdená výplň:** tri objekty majú presný tvar
  `{id:0,eventId:0,label:"",odd:1,bettingEnabled:false}`. Sú to prázdne stĺpce, nie príležitosti.
  Po ich odstránení zostáva 54 zápasov, 52 trhov a 104 skutočných výberov.
  Dva zápasy Call of Duty nemajú kurzy (`oppRows: []`); ich metadáta sa zachovávajú.
  Skutočné vypnuté výbery s kladnými ID a kurzom 1.0 ostávajú, napr. oba výbery Gremio.
- **Detail:** adresy `/kurzy/zapas/<názov>/<id>/co-sa-tipuje` boli v tom istom zázname
  nesprávne považované za prehľad. Záznam neobsahuje žiadne telo detailovej REST odpovede:
  jeho neprítomnosť preto nie je dôkazom prázdnej ponuky zápasu.
- **Zdroj:** používateľov filtrovaný JSONL `/tmp/tipsport-florbal-20261105-225612.jsonl`,
  tri manuálne screenshoty a očistené balíkové fixtures `offers/florbal_14.json`,
  `offers/esporty_188.json`. Súbor neobsahuje hlavičky ani cookies.
- **Typ:** potvrdené schémy a chyby nad týmto záznamom. V jeho TOP odpovediach neboli
  prázdne bunky; použitie rovnakého dekodéra `oppsTab` aj pre TOP je overené synteticky,
  nie samostatným natívnym TOP príkladom s výplňou.
- **Zmena parsera:** presne rozpoznané prázdne bunky sa vynechajú; iné poškodené typy vrátane
  bool/float ID stále odmietne atomicky. Nulová výplň nevytvorí falošný `eventId: 0`.
  Celý skutočný záznam bol prehratý a pri každej ponuke porovnané ID, eventId a ceny všetkých
  skutočných výberov vrátane súťažnej ponuky BLAST Rivals Fall.
- **Zmena prehľadu:** `?tab_id=` a výber Karta oddeľujú ceny aj zápasy jednotlivých kariet.
  Chybná či zatvorená karta neprevezme cudzie dáta; pozorované zápasy bez kurzov sa nestratia.
  Prepnutie karty odoberie staré výsledky a ignoruje jej dobehnuté odpovede. Polling tej istej
  karty je single-flight, aby pomalšia odpoveď nebola opakovane zahadzovaná ďalším pollom.
- **Zmena rozšírenia 0.2.1:** detail sa identifikuje podľa ID pred voliteľnou podstránkou,
  stále iba po explicitnom výbere. Podstránka toho istého zápasu výber zachová, iný zápas ho
  zruší; navigácia naďalej zvyšuje generáciu a zahadzuje staré požiadavky.
- **Dopad:** príjem ešportovej odpovede nebol v tomto prípade problém HTTP blokovania.
  Predzápasové snímky ostávajú `usable: false`; nepredstierajú kontinuitu ani automatické
  načítanie stránok a trhov, ktoré samotný prehliadač ešte nestiahol.
- **Overenie opravy:** offline sady na Pythone 3.11 a 3.14, celý natívny replay a Chrome E2E
  proti lokálnemu mocku prešli. E2E zachytil 40 buniek dodanej hádzanárskej detailovej fixture
  cez suffixovú URL, zachoval výber pri podstránke rovnakého zápasu a zrušil ho pri inom zápase.
  Skutočný lokálny panel overil oddelené ceny kariet, metadáta zápasov bez kurzov, STALE/uzavretú
  kartu, dobehnutú odpoveď starej karty aj pomalý poll. Nie je to automatizované overenie na
  skutočnom Tipsporte ani dôkaz nového nasadenia 0.2.1 v používateľovom Chrome.

### 35. MOUZ detail potvrdil úplné bunky; varianty boli roztrúsené podľa eventId
- **Zistenie:** po explicitnom výbere zápasu a obnovení používateľ potvrdil fungujúci detail
  `/kurzy/zapas/esporty-mouz-g2-esports/8736344/co-sa-tipuje` s rozšírením 0.2.1.
  Dve odpovede `GET /rest/offer/v3/matches/8736344` o 10:07:26 obsahujú 16 `eventTables`,
  45 rôznych `eventId` a 116 cenových buniek. V oboch odpovediach parser zachoval každú bunku
  s rovnakým ID, eventId, názvom a cenou; nebola potvrdená strata kurzov.
- **Kombinovaný trh:** `Víťaz 2. mapy a počet kôl v 2. mape` má skupinu
  `WINNER_MAP_AND_TOTALS_ROUND-2/m`, šesť eventov pre hranice 17.5 až 22.5 a 24 kurzov.
  Ich eventId nie sú v jednom súvislom číselnom intervale. Panel ich pred opravou zobrazil
  na pozíciách 2, 4, 22, 23, 29 a 41 medzi ostatnými trhmi; samotný riadok 20.5 mal správne
  iba štyri výbery. To na screenshote pôsobilo ako neúplná ponuka.
- **Zdroj:** používateľov filtrovaný `/tmp/tipsport-detail.jsonl`, následný screenshot
  a nezávislé porovnanie všetkých natívnych buniek s parserom a skutočným lokálnym panelom.
  Záznam ostáva mimo repozitára; žiadne celé HAR ani hlavičky sa nepridávajú.
- **Typ:** potvrdená reálna detailová schéma a chyba prezentačného radenia. Záznam nedokazuje
  kontinuitu aktualizácií ani úplnosť trhov, ktoré samotná stránka ešte nenačítala.
- **Zmena:** panel radí detailové varianty podľa názvu, natívnej skupiny, podmienky a popiskov.
  Varianty jedného trhu sú pri sebe a číselné popisky sa radia prirodzene. Poradie ponuky/TOP
  ostáva zachované; backend, schéma JSON, pôvodné eventId, ceny a hranica scannera sa nemenia.
- **Overenie:** skutočný Chrome nad lokálnym receiverom najprv zachoval všetkých 116 cien,
  ale zlyhal na súvislosti variantov. Po oprave sú všetky skupiny 16 tabuliek spolu, ceny a ID
  sú nezmenené; filter kombinovaného trhu zobrazí všetkých šesť variantov a 24 kurzov aj po
  ďalšom pollingu. Offline sada a izolované demo bez Telegramu tiež prešli.

### 36. Zoskupený prehľad rozlišuje natívne skupiny, eventy a ceny
- **Zistenie:** používateľ požiadal o prehľad podobný Tipsportu, aby vedel porovnať všetky
  prijaté kurzy. Plochá tabuľka opakovala kontext zápasu a miešala technické kódy s cenami.
  Prehľad teraz používa zápasové karty, skladacie skupiny, nezávislé eventové varianty a plné
  názvy výberov s cenou vedľa nich. Technické ID, časy a pôvod zostávajú v detailoch po variante.
- **Potvrdená identita:** v MOUZ detaile má 16 tabuliek iba 14 rôznych `eventStatId`.
  `WINNER_PISTOL_ROUND-1/m` aj `-2/m` sa opakujú pre prvé a druhé pištoľové kolo. Group key
  preto obsahuje aj natívny názov a endpoint, vždy v kontexte konkrétneho zápasu.
  V hádzanej je polčas/zápas jeden event s deviatimi cenami v troch boxoch; box nie je variant.
- **Zdroj:** reálny filtrovaný MOUZ záznam `/tmp/tipsport-detail.jsonl`, pôvodný hádzanársky
  detail a očistené fixtures florbalu/ešportov. Opakované odpovede toho istého detailu sa
  nesčítavajú. Dátový audit aj finálna kontrola opravnej dávky boli nezávislé od implementera.
- **Typ:** potvrdené schémy a prezentačné správanie nad týmito dátami; nie potvrdenie všetkých
  trhov webu, predzápasovej fázy alebo kontinuity aktualizácií.
- **Počty:** panel oddeľuje prijatú normalizovanú snímku od výsledku športového/textového
  filtra; rozlišuje zápasy, skupiny, eventové varianty a ceny. Coverage je naďalej po
  jednotlivých prekrývajúcich sa odpovediach. Pri zlúčení štyroch skúšaných zdrojov ostalo
  298 cien, nie súčet 300: dva výbery MOUZ sa v ponuke a detaile prekrývajú.
- **Interakcie:** názov trhu ponechá skupinu, podmienka/výber vyberie celé zodpovedajúce eventy,
  nikdy iba časť ich výsledkov. Zbalenie nemení počty. Stav skupín aj technických detailov
  je zápasovo izolovaný, prežije aktualizáciu a pri nezmenenom pollingu ostáva fokus aj scroll.
- **Overenie:** skutočný Chrome nad lokálnym receiverom porovnal každé ID, názov a cenu:
  MOUZ 1 zápas/16 skupín/45 eventov/116 cien; florbal 8/8/16/40; ešporty 54/52/52/104;
  hádzaná 1/9/14/40. Zachované dva zápasy bez kurzov, tri skutočné vypnuté ceny 1.0,
  tímové a yes/no podmienky aj deväťvýberový event. Reprodukované chyby izolácie zbalenia a
  vyhľadávania hranice prešli z RED na GREEN.
- **Bezpečnosť zobrazenia:** overené odlišné ceny toho istého zápasu v dvoch kartách, dobehnutá
  stará odpoveď, pomalé načítanie, chyba receivera, STALE/zatvorená vybraná karta bez fallbacku,
  doslovné zobrazenie HTML v názve bez vykonania, prázdny filter aj návrat dát. Desktop 1280px
  a mobil 375px vrátane rozbalenej provenance nemali vodorovný overflow; overené svetlé/tmavé
  zobrazenie a klávesnicový fokus. Offline sada a izolované demo bez Telegramu prešli.
- **Dopad:** mení sa iba `PREMATCH_PAGE`, nie JSON kontrakt, rozšírenie, parser ani scanner.
  `usable: false` a `available: false` sa nemenia; neaktívne zobrazenie používa `betting_enabled`.

### 37. Merací režim 0.3.0 oddeľuje odbery, prijatia a kontrolované intervaly
- **Zistenie:** implementovaný voliteľný merací kanál zaznamenáva verejné LE/LMEG/MID/LMSID/
  LMJPID/F_MATCH namespaces, žiadosti do miestností a prijaté mená udalostí. Handshake ani
  odoslaný JOIN_ROOM neznamenajú prijatú aktualizáciu. LM snímka dokazuje len svoje cenové bunky.
- **Zdroj:** `capacity.py`, `hub.py`, rozšírenie 0.3.0, syntetická fixture
  `fixtures/live_detail_patches.json` a lokálne Chrome skúšky 6. 11. 2026.
  Názvy protokolových vrstiev nie sú novým dôkazom ich celkového pokrytia na reálnom webe.
- **Typ:** potvrdené správanie implementácie na fixtures/mocku; kapacita skutočného Tipsportu,
  úplnosť nenačítaných tabuliek a kontinuita všetkých UO/LM zostávajú neoverené.
- **Zmena:** meranie je predvolene vypnuté, má vlastnú frontu, seq a `/ingest-measure`.
  Medzera merania nezneplatní LIVE. Kumulatívny heartbeat sa zlučuje maximom.
  Obsahy sa povoľujú iba pre max. päť ručne vybraných ID a iba UO/LM + ich LM REST.
  Session názvy sa anonymizujú; LSCBE má iba počty, súkromné payloady sa neposielajú.
- **Zistenie kontrolných intervalov:** prvá snímka je FULL, nie CURRENT. Drift sa sčíta medzi
  susednými snímkami; budúce UO ani návrat ceny nevymažú starší nepokrytý rozdiel.
  Report tú istú seq stratu z JSONL a série nepočíta dvakrát. Viac než 200 verejných
  namespaces sa neoreže; samostatná regresia zachová 205 aktualizovaných miestností.
- **Dopad:** `monitor.py` poskytuje localhost grafy a procesné vzorky, `capacity_report.py`
  nezávislý report oboch kanálov. [Postup T1–T4](tipsport-capacity-test.md) vykonáva človek,
  s vypnutým auto-resyncom a pozastavením pri odmietnutí/degradácii. Rotátor nie je súčasťou.

### 38. CDP odmietnutého upgradu a meracie E2E overené proti localhost
- **Zistenie:** Chrome for Testing pri odmietnutí upgradu mockom poslal
  `webSocketCreated` → `webSocketWillSendHandshakeRequest` → `webSocketFrameError`
  → `webSocketClosed`; HTTP handshake odpoveď s 403 neprišla. URL pokusu patrí udalosti
  Created; objekt `request` vo WillSendHandshakeRequest ju v tomto behu nemal.
- **Zdroj:** cielený lokálny Chrome/CDP záznam a `python -m surebet.tipsport_feed.e2e`
  6. 11. 2026. Bez automatizovaného prehliadača proti skutočnému Tipsportu.
- **Typ:** potvrdený lokálny priebeh, nie všeobecný prísľub poradia všetkých verzií Chrome.
- **Zmena:** meranie identifikuje pokus už pri Created a odmietnutie zaznamená aj z chyby
  handshaku; nezávisí iba od `loadingFailed` alebo HTTP odpovede. LIVE spracovanie chyby
  sa nemení podľa toho, či je meranie zapnuté. Sanitizovaný záznam neobsahuje URL query.
- **Ďalšie opravy z dôkazov:** E2E čaká na skutočné UO, nie iba na skoršiu REST snímku/heartbeat.
  Zachytený session názov aj nepovolený obsah LSCBE boli odstránené filtrami overenými v Chrome.
  Monitor pri strate vlastného `/series.json` prestane ukazovať zelený stav; overená aj obnova.
- **Overenie:** kompletné LIVE/PRE-MATCH/meracie E2E prešlo: LIVE 111 zápasov/622 výberov;
  testovací detail štyri tabuľky/deväť buniek/osem aktívnych; dve namespaces s prijatou
  udalosťou, nie tri vrátane handshake-only LMJPID. Dve kontrolné cenové zmeny:
  jedna pokrytá UO, jedna nepokrytá zmena rohov → DRIFT. HTTP 403 a WS odmietnutie zachytené;
  obsahy iba pre vybrané ID a iba UO/LM, žiadne súkromné markery.
  Offline sada prešla na Pythone 3.11, 3.14 a lokálnom 3.15; izolované demo bez Telegramu tiež.
- **Dopad:** meracia infraštruktúra má lokálny end-to-end dôkaz. Z mocku sa nesmie odvodiť
  reálny limit odberov ani potvrdená úplnosť vedľajších trhov. Výsledky manuálnych T1–T4 chýbajú.

### 39. PRE-MATCH športový experiment 0.3.1 má lokálny dôkaz atribúcie, nie dôkaz Tipsport kontinuity
- **Zistenie:** počiatočný celý `/rest/offer/v3/matches/{id}` sa uchová mimo životnosti detailovej
  karty. Po jej fyzickom zatvorení sa pripúšťajú iba `MID/UO` konkrétnej zvolenej športovej
  karty/generácie, s vlastným socketom a namespace. Pred novým ručným otvorením kontrolného
  detailu používateľ explicitne ukončí interval; cudzie a neskoré UO sa nikdy nezapočítajú.
- **Zdroj:** `prematch_experiment.py`, surový protokol 2 oboch kanálov, natívna sanitizovaná
  hádzanárska fixture `prematch/match_detail_8424987.json`, `e2e_prematch_experiment.py`
  a skutočný Chrome for Testing iba proti localhost, 6. 11. 2026.
- **Typ:** potvrdené správanie lokálneho meracieho mechanizmu. Nie nový záznam zo skutočného
  športového MID ani dôkaz aktualizácií rohov/futbalových handicapov na Tipsporte.
- **Pozorovaný mock:** zachovaných všetkých 40 natívnych cien. Tri synteticky zmenené príležitosti:
  šport pokryl dve, jedna ostala nepokrytá; z dvoch detail-only zmien pokryl jednu.
  Totals `oppId=2766116540`, `eventId=2295367308`: predikcia aj kontrola 2.13.
  Handicap `oppId=2766116542`, `eventId=2295367309`: predikcia 1.91, kontrola 2.16.
  UO z inej karty ani športové UO po konci výsledok neopravili.
- **Negatívne dôkazy:** nezmenené ceny sú `AMBIGUOUS_NO_CHANGES`, nie potvrdenie kontinuity.
  Aj zhodný meniaci sa prípad ponechá `continuity.proven=false`. Výpadok socketu a odmietnutie
  prístupu prerušia experiment. Bez kontrolnej snímky je porovnanie `null`, nie 40 odstránených cien.
- **Doručenie:** fyzické ID PRE-MATCH socketu sa eviduje aj pri vypnutom meraní; zapnutie preto
  zachytí existujúce spojenie bez nového subscription. Pred `detached` sa doodosiela zachytená
  meracia fronta; test zavrel kontrolnú kartu ešte počas blokovaného príjmu a snímka prežila.
  Uchováva sa iba fronta dát, nie spojenie zatvorenej karty.
- **Čas a identita:** warmup starší než úvodná snímka sa ignoruje. Pri rovnakom `at` rozhodne
  zdrojové `seq`; odlišný čas snímky čakajúcej na asynchrónne telo sa nesmie prebiť jej neskorším
  poradovým číslom. Prvá platná kontrola sa nemení neskoršími snímkami. Stránky/rozsahy ponuky
  sa nededuplikujú iba endpointom a dôkazy nikdy neprechádzajú medzi inštanciami workera.
- **Overenie:** plná offline sada na Pythone 3.11, 3.14 a lokálnom 3.15, cielené PRE-MATCH Chrome
  E2E aj pôvodné LIVE/PRE-MATCH/kapacitné E2E prešli. Popup a rekonštruovaný report overené
  proti skutočnému lokálnemu povrchu. Žiadny automatizovaný prehliadač proti Tipsportu.
- **Dopad:** [manuálny experiment](tipsport-prematch-sport-experiment.md) môže poskytnúť reálne
  záznamy pre rozhodnutie. Nesúlad s kontrolou sám nedatuje stratu odberu, najmä cez medzeru
  pred kontrolným REST. PRE-MATCH ostáva `usable:false`; žiadne udržiavanie detailových
  socketov, vlastné REST, umelé subscriptions ani rotátor sa nepridali.


### 40. Jednorazový automat 0.3.2: jeden odkaz, 15 minút, samostatne uložené dôkazy
- **Zistenie:** používateľom spustený automat pre jeden PRE-MATCH odkaz nahrádza ručné viazanie,
  obnovu, fyzické zatvorenie detailu, ukončenie intervalu a kontrolu. Športovú URL číta z natívneho
  katalógu podľa `match.superSportId`. Nehľadá ďalšie zápasy a neudržiava zatvorený socket.
- **Zdroj:** `chrome_extension/auto_measure.js`, `hub.py`, `experiment_export.py`,
  `e2e_auto_prematch.py` a Chrome for Testing výhradne proti localhost napodobenine.
- **Typ:** dôkaz fungovania lokálneho experimentálneho nástroja; nie dôkaz rozsahu MID/UO na Tipsporte.
- **Overenie:** reálny časovač odmeral celý 900-sekundový interval bez úvodného detailu, až potom
  otvoril kontrolu a uložil report. Celý beh vrátane prípravy/kontroly trval približne 909 s.
  Zostalo všetkých 40 natívnych cien; šport pokryl hlavný aj detailový totals, zámerne chýbajúci
  handicap bol označený ako nepokrytý. Export sa nezávisle prehral na rovnaký výsledok.
- **Negatívne vetvy:** zatvorenie popupu beh nepreruší; zrušenie aj počas predštartu funguje
  skutočným tlačidlom. Po zrušení už nevznikne kontrolná karta. Tichý prípad zostane nejednoznačný.
  HTTP 403 vyvolá zastavenie bez ďalšieho pokusu a bez falošnej finálnej snímky. Cudzia karta ostane nedotknutá.
- **Predpoklad športového testu:** po dokončení natívnych požiadaviek/čítania tiel, doručení fronty
  a ustálení REST snímok musí športová TOP/offer ponuka obsahovať vybraný zápas. Chýbajúci
  zápas skončí chybou ešte pred baseline, registráciou experimentu a časovačom, nie po 15 minútach
  ako údajne nepokrytý detail. Chrome regresia s platnou ponukou bez vybraného zápasu pred opravou
  nesprávne prešla do `baseline`; po oprave nevznikol interval ani kontrolná karta. Bežný
  pokrytý/nepokrytý scenár s prítomným zápasom naďalej prešiel.
- **Čerstvosť a zdroj:** baseline sa neprijme z požiadavky začatej pred hranicou obnovy; vlastná
  karta/generácia/inštancia sa kontrolujú aj pri finále. Cielený stavový smoke reprodukoval
  starú požiadavku aj cudziu kontrolu pred opravou a po oprave ich odmietol; platné vlastné snímky prešli.
- **Export sekvencie:** regresia s preloženými správami dvoch experimentov odhalila falošnú
  medzeru po vynechaní cudzieho UO. `measure_receipt` teraz zachováva iba fakt skutočne prijatej
  seq/času bez cudzieho cenového payloadu. Nie je to vymyslená wire správa, UO ani prečíslovanie.
  Nezávislé prehratie preto nezneplatní pôvodne úplnú prijatú sekvenciu.
- **Dopad:** receiver uloží Markdown, JSON s celými natívnymi snímkami a filtrovaný JSONL aj bez
  `--record`; porovnanie bez kontroly zostáva `null`. Dokumentovaný automat je ohraničená výnimka
  z ručného ovládania vlastných kariet. Žiadne priame REST, umelé subscriptions, vkladaný JavaScript
  do Tipsportu, plošné otváranie ani zmena `usable`/scannera. Reálne pokrytie zostáva predmetom
  používateľského testu v bežnom Chrome.


### 41. Nulový PRE-MATCH beh a oprava dôkazov 0.3.3
- **Používateľské pozorovanie:** experiment `c32892d8-e1b6-4004-822b-c58b514b2b23`, zápas
  `8587153`, futbalová športová karta: zatvorený detail 900 s, obe snímky 40 tabuliek,
  121 boxov a 347 cien; z toho 342 detail-only. Žiadny kontrolný cenový rozdiel ani oprávnené
  športové UO. Správny výsledok zostáva `AMBIGUOUS_NO_CHANGES`; nie potvrdenie kontinuity.
- **Zdroj a typ:** používateľom vložený Markdown report; lokálny JSON cez jeho `127.0.0.1`
  nebol dostupný. Ide o pozorovanie používateľského behu, nie o vývojársku automatizáciu Tipsportu.
  Namespace `?` a `UNKNOWN` bez dôvodov nedokazovali stratu ani existenciu odberu.
- **Príčina nedostatku merania:** pred registráciou mal cache metadát kľúč iba podľa typu správy,
  takže iný namespace/socket prepísal predchádzajúci connect/JOIN. Kontrola metadát iba v okne
  navyše neprávom označovala prípravnú registráciu za chýbajúcu, ak sa už neopakovala.
- **Zmena:** cache rozlišuje socket, namespace, smer a miestnosť. Report samostatne uvádza prijatý
  MID connect, odoslaný ODDS JOIN a prijaté športové UO. Pri neúplnej telemetrii vysvetlí
  `UNKNOWN`; `NO_SUBSCRIPTION` potrebuje doložené negatívne pozorovanie, nie samotné ticho.
  Kontakt iného socketu nepotvrdzuje konkrétny odber. UO musí mať aj v samotnom ráme správny
  doslovný MIDsk, správnu kartu/generáciu/inštanciu/socket a patriť do okna zatvoreného detailu.
- **Dostupnosť:** natívna detailová fixture používa `active`, ponuka `bettingEnabled`.
  Porovnávajú sa aj vypnuté/neocenené bunky a pridanie/odstránenie. Zoznamová bunka s identitou,
  ale bez ceny, nie je automaticky detail-only; parser uchováva jej identitu bez vymyslenej ceny.
  Explicitný `active` v syntetickom UO je test porovnania, nie dôkaz reálnej UO schémy Tipsportu.
- **Offline dôkaz:** skutočné `FeedReceiver.accept`/`accept_measure` na syntetickom priebehu dali
  štyri rozlíšené výsledky: detail-only pohyb + športové UO `COVERED`, rovnaký pohyb bez UO
  `MISSED`, doložený chýbajúci MID/ODDS `NO_SUBSCRIPTION`, platný tichý odber
  `AMBIGUOUS_NO_CHANGES`. Regresie parsovania, zberu, dostupnosti a starého kapacitného UO prešli.
- **Hranice dôkazu:** medzera meracej sekvencie už počas prípravy bráni negatívnemu záveru
  `NO_SUBSCRIPTION`. Budúce metadáta socketu nesmú spätne legitimizovať staršie UO; chýbajúca
  identita inštancie nie je zhoda dvoch neznámych hodnôt. Pri rovnakom čase rozhoduje pôvodná
  seq iba v rámci toho istého zdroja, nikdy medzi kartami.
- **Chrome mock 0.3.3:** prirodzený MID connect a ODDS JOIN sa zachovali aj bez UO. Rozhodujúca
  detail-only zmena aj explicitná zmena dostupnosti boli doručené zo športovej karty a dali
  `COVERED`; zámerne vynechaný handicap zostal `MISSED`. Úplne zachytená karta bez odberu aj
  skutočný JOIN nasledovaný LEAVE pred meracím oknom dali `NO_SUBSCRIPTION`, platný tichý
  odber zostal nejednoznačný. Dostupnostné UO je syntetické; ceny a tabuľky pochádzajú z natívnej fixture.
  Regresie používajú skrátený testovací časovač; nový reálny 15-minútový Tipsport beh sa tým nenahrádza.
- **Prenosný archív:** nový `report.json` obsahuje pôvodné sanitizované `evidence.records`.
  Skutočný súbor vygenerovaný Chrome mockom bol samostatne skopírovaný bez JSONL a prehraný
  so zakázanými sieťovými spojeniami na rovnaký `NO_SUBSCRIPTION`, socket a dôkazy odberu.
  Pozmenené koreňové agregáty nie sú vstupným dôkazom. Poškodený riadok sa odmietne s indexom;
  HTML uchováva aj konkrétne escapované dôvody prerušenia. Obe medzery exportu mali RED→GREEN regresiu.
- **Zachovanie existujúcich ciest:** prešiel manuálny PRE-MATCH Chrome experiment aj pôvodná
  LIVE/kapacitná Chrome sada vrátane výpadku, verziových medzier, odmietnutia a súbehu kariet.
  Offline sada prešla na Pythone 3.11, 3.14 a lokálnom 3.15; izolované demo s vypnutými štyrmi
  Telegram premennými vytvorilo štyri surebety s kladným minimálnym ziskom. Nejde o reálny Tipsport dôkaz.
- **Finálna kontrola:** prešla aj celá automatická Chrome sada vrátane odmietnutia starého receivera,
  chýbajúceho zápasu v športovej ponuke, zrušenia a HTTP 403 bez retry. Skutočný popup zobrazil
  samostatne MID connect, ODDS žiadosť a športové UO. Statický HTML report otvorený cez `file:`
  po vypnutí receivera zobrazil `COVERED`, oba konkrétne detail-only rozdiely, socket a relatívne
  odkazy na lokálne artefakty. To overuje rozšírenie/report, nie odbery skutočného Tipsportu.
- **Dodatočná hranica pôvodu:** tri poškodené syntetické záznamy ešte vedeli dať `COVERED`
  bez metadát socketu alebo s chýbajúcou cestou UO/viazania. RED→GREEN regresie teraz vyžadujú
  presnú známu inštanciu, kartu, generáciu a cestu aj skoršie nezávislé metadáta socketu.
  Chýbajúci zdroj nie je wildcard; neúplná TOP/offer odpoveď neurčuje detail-only identitu.
  Diagnostiky `UO_SOURCE_NOT_VERIFIED` a `SPORT_BINDING_INCOMPLETE` pomenujú chýbajúci dôkaz.
  Regresie pokrývajú aj chýbajúcu generáciu a neskoré metadáta; platný Chrome archív po sprísnení
  naďalej prešiel samostatným offline CLI. Pri vylúčenom UO nejde automaticky o stratu natívneho odberu.
- **Dopad:** ďalší reálny test musí zachytiť konkrétnu číselnú detail-only zmenu. Reporty bez
  pohybu nemenia rozhodnutie o architektúre. `continuity.proven=false`, `usable:false`,
  žiadne vlastné Tipsport požiadavky, umelé subscriptions, retencia socketov ani rotátor.


### 42. Druhý skutočný PRE-MATCH archív zostáva bez rozhodujúcej zmeny
- **Zdroj:** používateľský `assets/report.json`, experiment `ed362b34-6233-4b8c-b32f-e93d32170e89`,
  zápas 8587159 Anglicko – Chorvátsko. Súbor sa nemenil ani neprepisoval; nie je fixture na commit.
- **Fakt:** nezávislé prehratie pôvodných `evidence.records` dáva `AMBIGUOUS_NO_CHANGES`,
  375 príležitostí, 370 detail-only a nula zmenených cien/dostupností. Odber je `REQUESTED`,
  zber úplný a kontinuita `NO_OBSERVED_BREAK`, nikdy však `proven:true`.
  To odlišuje tichý platný záznam od dôkazu chýbajúceho odberu, nie od všetkých možných strát.
- **Časový kontext:** natívny detail obsahuje `dateClosed=2026-11-12T20:45:00.000+01:00`,
  približne päť dní po zázname. Nie je to zamýšľaný aktívny test krátko pred uzavretím ponuky.
- **Dopad:** používateľ schválil ďalší kontrolný experiment na LIVE cenách. Taký výsledok bude
  hovoriť iba o LIVE prehľade, nie o pôvodnej PRE-MATCH hypotéze.
- **Kompatibilita:** archív prešiel aj novým analyzátorom 0.4.0 so zakázaným `socket.connect`;
  bez receivera sa zachovalo pôvodné vyhodnotenie, vrátane úplného zberu.

### 43. Jednoklikový LIVE experiment 0.4.0 a hranice jeho dôkazu
- **Zmena:** jeden `/live/zapas/.../<id>` vytvorí vlastný `/live` prehľad a detail; po čerstvej
  úplnej natívnej LM REST snímke detail fyzicky zavrie. Odpočet patrí tomuto zavretiu, nie kliknutiu
  na Štart. Po intervale príde explicitný koniec a jediný vlastný kontrolný detail.
- **Zdroj a rozsah:** `GET /live/snapshot?tab_id=N` nepreberá dáta inej karty. Prehľad musí sám
  obsahovať už začatý, neskončený zápas. LE/LMEG určujú zoznamové oppId/eventId pred baseline;
  do následnej predikcie patria iba MID/UO presnej karty/generácie/cesty/inštancie a už doloženého socketu.
  Websocketové LM sa počítajú iba diagnosticky, bez predstieraného LM patch enginu.
- **Natívne telo:** HTTP LM obálka sa uchová celá. Nasledujúce patche tej istej odpovede sa
  aplikujú na kópiu `value`; in-place JSON Patch inak menil archivovaný úvodný kurz a pri `add`
  zvyšoval počet buniek pri každom čítaní. RED→GREEN regresia drží 9+1 buniek na 10 aj po opakovanom
  výsledku/exporte. Patch-only odpoveď nie je úspešná prázdna snímka.
- **Časová história:** po zatvorení detailu už neskorší natívny REST/WS nesmie nahradiť prefix,
  ktorý určil detail-only identitu. Regresia pokrýva aj obrátené doručenie a oneskorenú značku zavretia.
  `live_socket` cache rozlišuje socket aj stav; pred registráciou nesmie ping vymazať open/handshake.
- **Porovnanie:** zahŕňa číselné ceny, `active`, novú/odstránenú bunku aj chýbajúci kurz.
  Bez kontroly alebo pri internej chybe zostávajú počty nevyhodnotené (`null`), nie nulové.
  Cudzie LM obsahy sa do prenosného experimentu nekopírujú; pôvodný mseq zachová skutočný
  `measure_receipt`, nie prečíslovanie alebo syntetická wire udalosť.
- **Skutočný Chrome na localhoste:** prešlo všetkých 12 LIVE scenárov vrátane `COVERED`, `MISSED`,
  `NO_SUBSCRIPTION`, ticha, dostupnosti/topológie, skončenia zápasu, chýbajúceho zápasu/plnej LM,
  cudzieho a neskorého UO, zrušenia a HTTP 403 bez retry. Úvodná chyba update→reload rušila
  ešte necommitnutý dokument; oprava čaká na správnu dokončenú navigáciu pred čerstvou obnovou.
- **Zachovanie ručného merania:** samotné `experiment_id` neznamená automatické vlastníctvo;
  UUID má aj ručný PRE-MATCH test. Guard teraz porovná skutočné UUID automatu. Inak druhý ručný
  beh dostal chybný alert a CDP čítanie popupu čakalo na jeho zavretie. Celý ručný Chrome experiment
  následne prešiel vrátane nových UUID, ticha, dostupnosti, fronty po zatvorení, straty socketu a 403.
- **Interpretácia:** syntetické LIVE trhy a skrátené časovače overujú nástroj, nie Tipsport kapacitu
  ani schému všetkých reálnych trhov. `COVERED` potrebuje číselnú detail-only zmenu a zhodu
  porovnaného stavu; nulový pohyb nie je kontinuita. Medzera kontrolného REST neurčuje čas straty.
  Reálny test spúšťa iba používateľ v bežnom Chrome; žiadna retencia socketov, rotátor, vlastné
  Tipsport požiadavky, umelé subscriptions ani zmeny stale/usable pravidiel scannera.

- **Spoločný engine:** aktuálny `match_experiment.py` nahradil pôvodný `prematch_experiment.py`;
  PRE-MATCH a LIVE majú oddelený režim, zdroj a cesty reportov. Historické názvy sú v starších
  záznamoch vyššie zámerne zachované, nie sú to aktuálne importy alebo kompatibilitné aliasy.

- **Pôvodné cesty Chrome:** celá automatická PRE-MATCH sada, opakovaný ručný PRE-MATCH experiment
  aj pôvodná LIVE/kapacitná sada prešli. T3 má deterministickú úvodnú/kontrolnú LM a vyhodnocuje
  konkrétnu kartu detailu, nie prvý náhodný zdroj s rovnakým MID. Porovnanie normalizovaných
  kurzov kontroluje skutočné ceny/dostupnosť a `usable`; neatomicky čítané verzie nemusia byť zhodné.
- **Prvý negatívny LIVE beh:** `NO_SUBSCRIPTION` prešiel aj samostatne v novom receiveri.
  Skorší ping pri predregistračnej cache už nevymaže dôkaz open/handshake; žiadne chýbajúce
  metadáta sa pritom nedoplnili odhadom.
- **Prenosný report v Chrome:** skutočný `COVERED` report so zmenou 1.80→1.70 bol otvorený
  cez `file:` po vypnutí HTTP servera. JSON prešiel novým CLI so zakázaným `socket.connect` na
  totožný výsledok, súhrn aj odberové dôkazy. Screenshot zobrazuje vlastný LIVE prehľad, oddelený
  MID/ODDS/UO a nepreukázanú kontinuitu; nejde o automatizovaný reálny Tipsport test.

- **Finálne offline overenie:** celá `python -m surebet.tests` prešla na Pythone 3.11, 3.14
  a lokálnom 3.15 vrátane 40 LIVE regresií a exportov. Izolované demo s prázdnymi štyrmi
  Telegram premennými vytvorilo štyri skutočne spočítané surebety; minimálne zisky po zaokrúhlení
  boli 19.20, 6.00, 5.46 a 4.31 €. Prevádzkové súbory vznikli iba v dočasnom pracovnom adresári.

- **Skutočné prerušenie hostiteľa:** prvý dlhý localhost beh mal 361.98 s medzeru v príchodoch
  oboch kariet. `pmset -g log` potvrdil macOS Maintenance Sleep 03:50:21→03:56:24.
  Automat po návrate správne poslal `live_pause` pre stratu potvrdeného kontaktu, skončil `ABORTED`
  bez kontrolnej snímky a porovnávacie počty ostali `null`. Tento pokus nepotvrdil 900-sekundové
  pokrytie; pravidlá stale sa kvôli nemu nezmäkčili. Nasledujúce lokálne meranie používa iba dočasné
  procesové blokovanie uspania, nie zmenené pravidlá feedu alebo náhradné dáta.

- **Plných 15 minút bez zrýchlenia:** nový localhost beh s overenými procesovými power assertions
  odmeral 900.004 s po fyzickom zatvorení detailu. Z deviatich príležitostí bolo sedem detail-only;
  jedna cena sa zmenila 1.80→1.70, prehľadové UO ju pokrylo a ostatné porovnané stavy sa zhodovali.
  Výsledok `COVERED`, pokryté 1, nepokryté 0; MID pripojený, ODDS požiadaný, úplný zber, bez
  pozorovaného prerušenia a stále `continuity.proven=false`. Kontrolný REST začal 0.377 s po konci.
  Po vypnutí receiver HTTP servera sa samotný JSON prepočítal so zakázanou sieťou na totožný
  výsledok, súhrn a odberové dôkazy. Ide o syntetický kontrolný beh, nie reálne Tipsport pokrytie.

### 44. LIVE príprava po úvodnom prechode na športovú cestu (0.4.1)
- **Zdroj a fakt:** používateľský screenshot Birkirkara – Żabbar (`8733373`) a pasívny lokálny
  `/status` z 8. 11. 2026. Rozšírenie už bolo 0.4.0, karta `/live/futbal-16` v generácii 2.
  LE mal 106 zápasov a nadväzujúce verzie, LMEG nemal úvodný snapshot; jeho prijaté patche sa
  bufferovali. Výsledok `STALE`, nula cenových príležitostí a meranie sa správne ešte nespustilo.
- **Príčina v kóde:** automat otvoril `/live` a požadoval pôvodnú kartu/generáciu/cestu aj po jej
  úvodnej zmene na športový prehľad. Generačný filter zároveň správne zahodí rozčítané odpovede
  starej cesty. Bez úplných LE/LMEG sa nesmie odvodiť aktuálnosť iba z patchov alebo pingu.
  Z aktuálneho stavu nemožno spätne určiť presné načasovanie konkrétnej stratenej REST odpovede;
  nový HAR nebol dodaný a nepredstierame dôkaz o zmene Tipsport endpointu.
- **Reprodukcia:** localhost stránka počas vlastných natívnych REST odpovedí prejde cez
  `history.replaceState` na športovú URL, LMEG odpoveď dorazí neskôr. Pôvodný automat skončil
  timeoutom bez baseline, začiatku intervalu či kontroly (RED).
- **Zmena 0.4.1:** iba pri úvodnom prechode z `/live` na pozorovanú športovú cestu a pred
  registráciou môže automat raz fyzicky zavrieť prípravný prehľad a vytvoriť čistú vlastnú kartu
  na tejto URL. Tá má Network zber pred navigáciou a musí sama dodať oba zdravé streamy.
  Žiadne preznačenie starého REST, prevzatie cudzej cache, číselné resetovanie stratenej
  sekvencie ani ďalší zápas. Ďalšia zmena či odmietnutie skončia bez ďalšieho pokusu.
- **Overená opravená cesta:** rovnaký localhost scenár došiel k fyzickému zatvoreniu detailu,
  prijal presné prehľadové detail-only UO a dal `COVERED` s úplným zberom (GREEN).
  Nový zdroj mal vlastné LE aj LMEG a JSONL prehratie zachovalo výsledok; pôvodná používateľská
  karta ostala nezmenená. Ide o opravu prípravy merania, nie dôkaz skutočného Tipsport pokrytia.
- **Diagnostika a dopad:** popup pri príprave uvádza konkrétne dôvody receivera, napr.
  `LMEG: čaká na snapshot`, aj v záverečnom timeoute. Pravidlá stale/usable a parser bežného
  LIVE feedu sa nemenili. Ďalší reálny beh vyžaduje obnoviť rozšírenie na 0.4.1; vývojárske
  Chrome overenie zostáva výhradne na localhoste.

- **Regresie 0.4.1:** celá automatická LIVE Chrome sada prešla vrátane nového úvodného SPA
  prechodu v pozitívnom `COVERED` aj negatívnom `NO_SUBSCRIPTION`. Obe vetvy vyžadujú úplný zber
  novej karty, vlastné LE/LMEG, zavretý prípravný prehľad a zhodné offline prehratie; prípravné
  straty starej karty sa nezamieňajú za dôkazy novej. Prešli aj všetky offline testy na Pythone
  3.11, 3.14 a 3.15 a izolované demo so štyrmi kladnými surebetmi a vypnutým Telegramom.

- **Zachovanie pôvodných Chrome ciest:** prešla aj celá automatická PRE-MATCH sada a pôvodná
  LIVE/kapacitná sada vrátane verziových medzier, odhlásenia, výpadku, obnovy, súbehu kariet,
  odmietnutia WS, HTTP 403 a filtrovania súkromných dát. Skutočný localhost popup po oprave
  zobrazil `LIVE`, fyzicky zatvorený detail, bežiaci odpočet a vlastný športový prehľad `CONNECTED`;
  stav mal 111 zápasov a 622 príležitostí. Nové Chrome regresie majú QA interval 8 s,
  nie predstieraný nový reálny 15-minútový Tipsport dôkaz.

### 45. Prvý rozhodujúci reálny LIVE beh: Hoffenheim – Schalke, bez MID/UO odberu prehľadu
- **Zdroj:** používateľský `assets/report (2).json`, experiment
  `59e3a6fb-d760-4f57-9d72-77dd8c1e186f`, zápas `8301716`, rozšírenie 0.4.1.
  Archív sa nemenil ani nekopíroval do fixtures. Nezávislé CLI prehratie pôvodných 332 dôkazových
  riadkov so zakázanými `socket.connect` aj `connect_ex` obnovilo totožné výsledky a diagnostiky.
- **Priebeh:** skutočný LIVE, 8. 11. 2026 približne 20:39–20:54 CET, 52. až 67. minúta,
  obe snímky pri skóre 2:0. Detail bol fyzicky zatvorený 900.068 s, kontrolná požiadavka začala
  1.764 s po explicitnom konci. Obe natívne LM obálky obsahujú plnú hodnotu, nie len patch.

| Snímka | Tabuľky | Príležitosti | Detail-only oproti prehľadu |
|---|---:|---:|---:|
| Počiatočná | 49 | 461 | 451 |
| Kontrolná | 33 | 257 | 247 |

- **Priama kontrola ID:** úvodná LMEG snímka viazaného prehľadu obsahovala pre tento zápas
  10 príležitostí. Rozklad všetkých natívnych `eventTables/boxes/cells` po `(oppId,eventId)`
  potvrdil ceny i identitu oproti výsledku. Súhrnných `detail_only_opps=456` počíta zjednotenie
  oboch snímok, nie iba počiatočnú snímku.
- **Skutočný drift:** 220 existujúcich príležitostí malo inú číselnú cenu, z toho 210 detail-only.
  Ďalších 209 príležitostí v kontrolnom tele chýbalo a 5 pribudlo; medzi spoločnými ID nebol
  žiadny obrat `active`. Všetkých 214 zmien prítomnosti bolo detail-only. Predikcia vedená
  výhradne prehľadovým UO nepokryla 434 rozdielov celkovo, z toho 424 detail-only.
  Tieto počty netvrdia, že bežný LMEG kanál neaktualizoval hlavné kurzy.

| Detail-only príležitosť | oppId / eventId | Pôvodná cena | Kontrolná cena |
|---|---|---:|---:|
| Góly v zápase: menej ako 2.5 | 2757664276 / 2292010221 | 5.70 | 3.80 |
| Góly Schalke: viac ako 0.5 | 2757664303 / 2292010235 | 1.97 | 2.52 |
| Handicap Schalke +1.5 | 2757664510 / 2292010302 | 4.25 | 5.00 |

- **Odberový dôkaz:** prehľadová karta `53244270`, generácia 1, `/live/futbal-16`,
  jeden fyzický socket s Engine.IO handshake a 36 pingmi v okne. Pôvodná meracia sekvencia
  od `measure_start` po `live_window_end` je súvislá 1–50, bez preznačenia alebo dopĺňania.
  Prijaté verejné namespaces boli `B`, `LEIsk`, `LMEGIsk`; session zostala anonymizovaná.
  Nebol žiadny `MID8301716sk`, `JOIN_ROOM ODDS` ani oprávnené UO. Výsledok je
  `NO_SUBSCRIPTION`, jednotlivé nepokryté príležitosti `MISSED`, nie tichý nejednoznačný trh.
- **Rozdiel oproti PRE-MATCH:** otvorené LIVE detaily preukázateľne pripojili
  `LMJPID8301716sk` a `F_MATCH8301716`, nie MID/ODDS. Ich obsah/protokol sa týmto behom
  nedekóduje. `continuity=UNKNOWN` neznamená medzeru zberu: chýba samotný cieľový odber,
  hoci fyzický socket žil; `continuity.proven` naďalej ostáva `false`.
- **Hranice a dopad:** pre tento zápas a cestu nefungovalo udržiavanie detailu cez MID/UO
  otvoreného LIVE prehľadu. Nejde o univerzálny záver pre iné športy, PRE-MATCH ani iné kanály
  vrátane LMEG alebo LMJPID. Presný čas cenových zmien medzi snímkami nepoznáme; malá kontrolná
  medzera sama neurčuje stratu odberu. Rohové trhy sa v zachytených telách nenachádzajú
  (rohové štatistiky nie sú kurzy), preto ich pokrytie nevyhodnocujeme. Samostatné posúdenie
  natívneho LIVE detailového kanála je ďalšia otázka, nie zavedená retencia socketov či rotátor.

- **Kontrola pred filtrom obsahov:** záverečný heartbeat prehľadu má kumulatívne 897 LE,
  906 LMEG a 68 LEDC udalostí; jeho metriky namespaces obsahujú iba `B`, `LEIsk`, `LMEGIsk`
  a anonymnú session. Nie je v nich ani cieľové `LMJPID8301716sk`/`F_MATCH8301716`, ani UO.
  Neprítomnosť detailného odberu tohto prehľadu teda nestojí iba na MID filtri cenovej predikcie;
  potvrdzujú ju aj nezávislé názvy a počty pred filtrovaním obsahov.
- **Otvorená hypotéza:** či iný LIVE prehľad alebo iný natívny stav stránky môže prirodzene
  odoberať LMJPID a aké cenové udalosti tento kanál posiela, z tohto archívu nevieme.
  Samotné pripojenie LMJPID v detaile nedokazuje tvar UO, obsah LM patchov ani pokračovanie
  po zatvorení detailu. Bez reálneho payloadu nerozširujeme MID parser odhadom na LMJPID.


### 46. LMJPID meranie otvoreného LIVE detailu a samostatného prehľadu (0.4.2)
- **Zdroj a hranica:** audit existujúceho zberu, používateľský archív zo zistenia 45,
  offline regresie a skutočný Chrome for Testing výhradne proti localhost `devmock.py`.
  V dodaných záznamoch sú LMJPID connecty, nie autentický cenový payload LMJPID.
  Ani tento vývojový beh neovládal skutočný Tipsport a nepotvrdzuje jeho websocketovú schému.
- **Opravený zber:** všeobecná kapacitná vetva už vedela poslať vybrané `ws_test/LM`,
  no automatický LIVE experiment sa pri `liveTest()` vrátil ešte pred týmto zberom.
  Vybrané verejné LMJPID/LM teraz ostávajú v pôvodnej meracej stope aj v tejto vetve.
  Whitelist obsahov ostáva UO/LM, najviac päť explicitných ID; žiadne session payloady ani hlavičky.
- **Ručný test, nie ďalší automat:** explicitne zvolený LIVE prehľad a detail vytvoria
  vlastné UUID s `mechanism: lmjpid`. Pôvodný 15-minútový MID/UO automat ani PRE-MATCH
  hypotéza sa nemenia. `stages.detail_open` porovná úvodný REST a kontrolný REST
  s LM iba pôvodného otvoreného detailu. `stages.overview_only` použije kontrolu ako nový
  základ a po fyzickom zatvorení pripustí iba LM viazaného prehľadu.
  Koreňový `outcome`/`summary` patrí druhej fáze; ľudský report aj popup zobrazujú obe oddelene.
- **Kontrolná hranica:** existujúce tlačidlo Obnoviť na meranom detaile najprv zapíše
  `live_lm_control` s pôvodným časom, identitou detailu a jeho skutočným `measure_dropped`.
  Plánovaný reload aj nový socket po tejto značke sú mimo meracieho okna, nie falošný výpadok.
  Pred kontrolou zatvoreného detailu je povinné explicitné `live_window_end`.
- **Zdrojový dôkaz:** rovnosť známej inštancie/karty/generácie/cesty a skorší open + Engine.IO
  handshake + prijatý connect toho istého fyzického socketu. Budúci ACK neautorizuje skorší LM.
  `live_socket.capture_start` pred výslovným reloadom prehľadu vyradí staré socketové potvrdenia,
  aj keď Chrome nevyšle jednotlivé close udalosti. Skutočne pozorované načítanie po tejto
  značke umožní provenienciu navigácie; samotné pripojenie debuggeru ju nenahrádza.
  Connect request, prijatý ACK, prípadný JOIN a cenový LM ostávajú samostatné.
  Pre LMJPID sa nepredpokladá MID-špecifický `JOIN_ROOM ODDS`.
- **Dekóder:** `lmjpid.py` rozpozná iba samopopisnú `matchPatches.patches` obálku zhodnú
  so známym REST tvarom, s plným `value` alebo nadväzujúcim `version + patch`.
  Localhost LM rámce s touto obálkou sú **syntetické**, nie objavený natívny WS formát.
  Neznámy tvar dá `UNKNOWN/UNSUPPORTED_LM_SCHEMA` a zostane celý v dôkazoch.
  Aplikácia packetu je atómová; medzera, konflikt duplicitnej verzie a chyba patchu sa
  nezahoja ďalším patchom. Staršia kontrolná snímka nepotvrdí novší stav a zhodné ceny
  bez dosiahnutej kontrolnej verzie nedajú `COVERED`.
- **Finančný rozsah:** porovnávajú sa všetky identifikované `(oppId,eventId)` naprieč
  tabuľkami/boxmi, ceny, `active`, prítomnosť a výmena identity. Neplatný vedľajší trh
  sa nesmie ticho vynechať z údajne úplného stavu. Plný syntetický LM aktualizoval víťaza,
  rohy, handicap aj polčasy; dostupnostná zmena sama nie je rozhodujúca číselná detail-only zmena.
- **Opravy falošného potvrdenia reprodukované RED→GREEN:** kontrolná verzia pod aplikovaným
  stavom; chýbajúca meracia seq prehľadu schovaná za väčšou nezávislou seq detailu;
  starý LMJPID ACK po novom načítaní dokumentu; zmrazený starý prehľad pri ďalšom ručnom teste.
  Výslovné nové načítanie teraz prijme vlastné čerstvé LE/LMEG bez prepisu starého časového
  dôkazu. Stará aj nová analýza ostávajú oddelené.
- **Pozorovaný localhost Chrome výsledok, nie Tipsport:**

| Fáza | Výsledok | Pokryté zmeny | Nepokryté zmeny |
|---|---|---:|---:|
| Otvorený detail | MISSED | 1 | 1 |
| Iba viazaný prehľad | COVERED | 1 | 0 |

- **Výpadky a súkromie:** neznámy obsah, verzia s medzerou a odhlásenie sa zachytili
  aj počas pôvodnej automatickej vetvy; meranie nepovýšilo tieto správy na LIVE scanner feed.
  Reálny localhost HTTP 403 pri WS upgrade pozastaví aj ručný LIVE experiment, nielen
  PRE-MATCH/automat. Zdravý samostatný LIVE prehľad zostane použiteľný; žiadne obchádzanie.
- **Export a diagnostika:** celý trojsnímkový výsledok vrátane pôvodných LM a meracích
  receipts je v prenosnom `report.json`. Server môže byť vypnutý; CLI prehratie so zakázanými
  `socket.connect`/`connect_ex` dá rovnaké fázy a ignoruje upravené koreňové súčty.
  `UNKNOWN` uvádza chýbajúce dôkazy aj slovenské vysvetlenia; ani `COVERED` neznamená plnú
  kontinuitu (`FINITE_OBSERVATION_ONLY`, `continuity.proven=false`).
- **Kompatibilita:** pôvodný skutočný archív zo zistenia 45 po zmene nezávisle zostal
  `NO_SUBSCRIPTION` s rovnakým driftom, bez sieťového spojenia. Nezmenil sa na PRE-MATCH dôkaz.
- **Ďalší reálny dôkaz:** používateľov ručný LIVE beh podľa
  [postupu LMJPID](tipsport-capacity-test.md#ručný-live-lmjpid-test-otvorený-detail-a-potom-iba-prehľad-042),
  potom samostatný aktívny PRE-MATCH beh. Potrebujeme autentický cenový LM rámec a
  číselnú detail-only zmenu po zatvorení detailu. Jeden úspech stále nepreukazuje všetky
  zápasy/trhy; retencia socketov, rotátor ani plošné otváranie sa neimplementovali.

- **Súbeh REST a LM:** novší LM môže prísť medzi začiatkom požiadavky a dočítaním staršej
  REST baseline. Verzie od začiatku požiadavky sa prehrajú ako warmup, inak by nasledovný
  korektný patch vyzeral ako medzera. Warmup určuje iba stav na začiatku okna;
  nezvyšuje počet aplikovaných správ v okne ani rozhodujúce cenové pokrytie.
  Regresia zachová pôvodnú cenu baseline, samostatnú cenu začiatku okna a finálnu predikciu.

- **Počty a prítomnosť:** pôvodná REST baseline a stav po warmupe majú samostatné počty,
  ceny aj príznaky prítomnosti. Bunka pridaná pred oknom sa nesmie vykázať ako pôvodne
  prítomná; bunka odstránená počas warmupu zostáva v inventári dôkazov. Report zobrazuje
  aj cenu na začiatku okna, aby pokrytie nezahŕňalo staršie zmeny z prípravy testu.

- **Ručný PRE-MATCH export:** spoločné **Uložiť report testu** v popupe uloží aj ručný MID/UO
  experiment, nielen LMJPID. Výber rešpektuje aktuálny test; automat má samostatný export.
  Netreba receiver s `--record` ani dodatočný terminálový report. Pôvodné prijaté dôkazy sú
  vložené do JSONu a prvý export daného UUID sa nemení.

- **Ručný začiatok PRE-MATCH zberu:** manuálny výber pôvodne neodovzdával dôkaz obnovy
  športovej karty a aj bezstratový mock bez MID končil bez `NO_SUBSCRIPTION`. Registrácia teraz
  pripustí `sport_capture_from_navigation` iba po skutočnej novej Document navigácii vyvolanej
  popupom na tej istej karte/ceste/generácii; stlačenie tlačidla samo nestačí.
  Chrome regresia prešla z RED na GREEN: nová športová karta bez MID/ODDS, meniaci sa
  detail-only kurz, plný kontrolný REST → `NO_SUBSCRIPTION`, 0 pokrytých zmien.
  Samostatne overené: vypnutie/zapnutie merania bez novej navigácie nedokáže súvislý zber
  a nesmie dať `NO_SUBSCRIPTION`. Pre ďalší beh sa používajú nové meracie karty.
  Ide o localhost dôkaz správnosti merania, nie o výsledok skutočného Tipsport PRE-MATCH.

- **Validácia pôvodného REST archívu:** prísny `LMStream` prijal obe skutočné LM REST telá
  z používateľovho archívu zistenia 45 (baseline verzia 1408, kontrola 1728). To overuje
  kompatibilitu s týmito REST snímkami, nie formát natívnych LM cenových rámcov.

### 47. Reálne tenisové záznamy: LM aktualizuje otvorený detail, prehľad nie; PRE-MATCH má odber, ale tiché ceny
- **Zdroj:** používateľove prenosné `assets/LIVE-report.json` (experiment
  `50a96384-e469-4b8f-803c-92c11e08eadb`, Tjen Janice – Linette Magda, 8748400)
  a `assets/PM-report.json` (`12727a73-b802-4484-8147-0da8cccb0118`,
  Reco Alexandre – Carboni Lorenzo, 8751495), zachytené bežným Chrome 9. 11. 2026.
  Oba pôvodné výsledky sa najprv nezávisle reprodukovali so zakázaným sieťovým prístupom.
  Pôvodné súbory sa nemenili; surové používateľské záznamy sa nekopírovali do fixtures.

#### Otvorený LIVE detail
- **Natívny formát:** `42/LMJPID8748400sk,["LM",{"patch":[…],"version":N}]`.
  `patch` a `version` sú priamo v argumente udalosti, nie v skúšobnej REST obálke z bodu 46.
  REST ďalej používa `matchPatches.patches` s `value`/`patch`.
  V pôvodnom cenovom okne 206.130 s je 12 LM verzií 94–105 nad baseline verziou 93.
  Starší packet 93 pred novou baseline a kontrolné 143–144 po konci iného okna sa nepripisujú tomuto pokrytiu.
- **Rozsah:** 2 581 skutočných JSON Patch operácií: 1 004 replace, 791 remove, 784 add,
  2 move. Menia `eventTables`, `eventTableGroups`, skóre, míľniky a podávajúcu hráčku.
  Indexové cesty patria aktuálnemu priebežne patchovanému stavu; identita cien zostáva
  `(oppId,eventId)`. Pozorovali sa finančné prechody v 42 rôznych ID tabuliek počas okna,
  vrátane gamov, setov, handicapov, es, dvojchýb a presných výsledkov.
- **Kontrola:** pôvodná snímka má 39 tabuliek/255 cien, kontrola 40 tabuliek/251 cien.
  Priame prehratie všetkých 12 natívnych patchov vytvorilo **celý rovnaký objekt zápasu**
  ako kontrolný REST verzie 105, nielen rovnaký súčet alebo hlavný kurz.
  Po oprave automatického vyhodnotenia: `COVERED`, 237 zmenených stavov príležitostí,
  237 pokrytých, 0 nepokrytých a 0 nezhôd. Detail-only: 229 zmien stavu, z toho
  177 číselných zmien cien, všetky pozorované zmeny pokryté. Zmien dostupnosti je celkovo 54.
- **Oprava analýzy, nie chyba používateľa:** pôvodný výsledok `INVALID_EVIDENCE`
  kombinoval nepodporovaný skutočný wire tvar a falošnú `MEASUREMENT_SEQUENCE_GAP`.
  Kontrolná REST snímka má capture `at=1794204262.534`, ale seq 110 pridelenú až po
  `getResponseBody`. Pôvodné prijaté metadáta seq 108 a 109 majú capture
  `1794204262.543` a `1794204262.562`; v archíve sú. Časový rez ich nesprávne vynechal.
  Prijatá meracia sekvencia sa teraz audituje po pôvodnú seq kontroly rovnakého zdroja.
  Časové okno cien sa nerozširuje. Žiadna seq ani pôvodný záznam sa nemení/nevymýšľa.
  Regresia RED→GREEN potvrdila zdravý súbeh aj opačný prípad: skutočne odstránená
  prijatá správa naďalej dá `INVALID_EVIDENCE/MEASUREMENT_SEQUENCE_GAP`.

#### LIVE iba s tenisovým prehľadom
- **Zdroj a interval:** viazaný `/live/tenis-43` po fyzickom zatvorení detailu,
  414.991 s; kontrolná požiadavka začala 4.272 s po výslovnom konci.
  Baseline verzia 105 má 251 cien, finálna verzia 142 má 238.
- **Výsledok:** `NO_SUBSCRIPTION`; úplný bezstratový zber navigácie má socket aj
  Engine.IO handshake, ale žiadny cieľový LMJPID request/ACK a žiadne cieľové LM.
  Metadáta prehľadu obsahujú iba B, LEIsk, LMEGIsk a anonymnú session; nie cieľový MID.
  Prehľad preto v tomto behu neudržiaval detailové aktualizácie ani cez pozorovaný MID/UO.
  Oproti baseline je 314 nepokrytých zmien stavu, z toho 306 detail-only
  a 167 číselných detail-only zmien; dostupnostných zmien celkovo 139.
  Nepokryté sú napr. počty gamov, gamové handicapy, esá/dvojchyby a presné výsledky.
- **Hranica:** medzera ku kontrole sama neurčuje čas jednotlivých zmien.
  Je to dôkaz pre tento zápas a tento prehľad, nie všetky športy/stránky
  ani dôkaz, že nikdy nemôže existovať iný prirodzený spoločný odber.

#### PRE-MATCH športová karta
- **Odber je skutočne doložený:** `/kurzy/tenis-43` má na jednom správne viazanom sockete
  prijatý ACK `MID8751495sk` a odoslaný `JOIN_ROOM ODDS` pred zatvorením detailu.
  Zber navigácie je úplný, v okne sú pingy toho istého socketu a nie je pozorovaný výpadok.
  Pripojenie namespace, žiadosť ODDS a prijatá zmena ceny sú stále tri rôzne dôkazy.
- **Výsledok:** `AMBIGUOUS_NO_CHANGES`. Za 813.806 s neprišlo cieľové športové UO.
  V oboch snímkach je rovnakých 140 cien aj stavov dostupnosti, z toho 138 detail-only.
  Jediný rozdiel celých REST tiel je necenové `ticketArenaTicketsCount`; nie kurzová aktualizácia.
  Kontrolná požiadavka začala 14.075 s po konci. `continuity.proven` ostáva false.
  Tento beh nepreukazuje chýbajúci odber ani úplné detailové pokrytie.
- **Výber ďalšieho zápasu:** baseline vznikla 06:16:09 UTC, `match.dateClosed` ukazuje
  09:10:00 UTC (rozdiel približne 2 h 54 min). Toto pole nie je dôkaz cenovej aktivity;
  ďalší test má vybrať nezačatý zápas bližšie k plánovanému začiatku a s pozorovaným pohybom.
  Rozhodujúca je aspoň jedna číselná detail-only zmena, nie ďalší tichý odber.

#### Dopad na implementáciu a otvorené otázky
- Merací dekóder a localhost mock prešli na pozorovaný natívny LM tvar; skúšobná
  WebSocket obálka `matchPatches` a mockový `live_lm_value` sa odstránili.
  Neznámy tvar, výpadok, skutočná medzera alebo chyba patchu stále neumožnia cenové potvrdenie.
  Collector rozšírenia 0.4.2, scannerový LIVE parser ani poskytované trhy sa nemenili.
- Otvorený LIVE detail má pre tento interval doloženú aktualizáciu celého kontrolovaného stavu.
  Samotný vybraný LIVE prehľad nestačil. Pôvodná PRE-MATCH detail-only hypotéza zostáva otvorená.
  Žiadna retencia socketov, rotátor, umelé subscriptions, priame Tipsport REST ani
  automatizované ovládanie skutočného Tipsportu sa nepridali.
