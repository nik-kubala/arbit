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
