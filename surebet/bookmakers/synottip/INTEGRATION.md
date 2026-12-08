# Synottip – integrácia

Adaptér: `surebet/bookmakers/synottip/` · identita `Synottip` (rodina `Synottip`) · web https://sport.synottip.sk/
Stav k 8. 12. 2026: po obnovení príjmu skončila prvá navigácia nového automatu o 01:31:47 CET odpoveďou HTTP 302 na `GET https://sport.synottip.sk/`. Gateway zachoval `denied/redirect`, generáciu 2; v okne 401 bolo 0/10. Nešlo o odpoveď API. Uložená diagnostika neobsahovala `Location` ani MIME, takže cieľ a dôvod presmerovania nepoznáme.
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

Pri neznámom presmerovaní neskúšať inú URL či trasu a neodstraňovať zákaz kvôli meraniu. Staršia už otvorená karta na `/sk/najtipovanejsie` nie je dôkazom cieľa tejto 302. Až doložený podporovaný vstup umožňuje rozhodnúť o zmene navigácie; samotná zhoda domény nestačí.

`tools/bet365-cdp/synottip-document.mjs` je zdrojová diagnostika pre koordinované zapojenie do automatu pred prvou navigáciou. Číta odpoveď hlavného rámca, nič neposiela a nepovoľuje presmerovanie. Zaznamená stav, bezpečnú časť rozpoznanej verejnej URL, vzťah k originu, MIME a viditeľnosť hlavičiek; neukladá hodnoty cookies, neznáme cesty, query, fragment ani telo. `*_seen=false` znamená len „CDP hlavičku neukázalo“. Produkčné vydanie `c4e55c6` tento záznam nevytváralo.

## Čo adaptér zbiera

PREMATCH: všetky športy, zápasy a trhy, ktoré príde CDP automat (`tools/bet365-cdp/main.mjs`,
sites `synottip` – samostatný `TiposCollector` zo `SITES.synottip` v `tipos.mjs`). Zoznamy športov
(`GetWebStandardEvents {CategoryID}`) a detaily zápasov (`GetWebStandardEventExt {EventID}`).
LIVE sa nezabiera (`info.live=False`): CDP automat LIVE pre Synottip nestačí. Všetky trhy a výbery
idú do kontraktu; význam (`Semantics`) má len trh s dôkazom vyhodnotenia (`mapping.RULES`
podľa herného plánu SYNOTtip 2026 č. 000347/2026).

## Objavovanie zápasov a trhov

**Športy z katalógu** (29. 11. 2026). Zberač si každých `CATALOGUE_SEC` (600 s) vyžiada katalóg
`GetWebStandardCategories {TimeStamp: 0, IncludeLiveCategories: false}` (natívna stránka ho volá sama každých
60 s, s LIVE kategóriami) a zbiera každý šport prvej úrovne, ktorý má podkategórie; skratky („Slovensko -
Superliga“, „Extraliga“, „NHL“, „Davis Cup“) podkategórie nemajú a ich zápasy sú v športe. Pasívne zachytená
natívna odpoveď z 29. 11. 2026 mala 27 takých športov (doteraz 8 doložených: 28 futbal, 31 hokej, 2 tenis,
41 volejbal, 5 basketbal, 54 hádzaná, 43 stolný tenis, 97 e-športy; nové napr. 32 baseball, 44 futsal,
42 šípky, 53 snooker, 36 MMA, 206 eFutbal). Posledný katalóg, typy trhov a hlavné typy sa ukladajú do
`synottip-state.json`, takže nové načítanie stránky katalóg neopakuje. Nečitateľný alebo odmietnutý katalóg
športy nemení; pred prvým katalógom platí `SITE_SPORTS`. `synottip_sports` zúži zber aj katalóg. Tipos ostáva
na pôvodných 4 športoch a pôvodných typoch – jeho požiadavky sa nemenia.

**GameIds = GAME_IDS ∪ AvailableGames ∪ hlavné typy.** `AvailableGames` (pole 2 odpovede,
`GameFilterItem{Id, Name}`) je filter ponuky športu – typy trhov, ktoré šport práve ponúka, okrem hlavného
trhu (19 „Zápas“, 2 „Víťaz“, …). Zberač z prvej stránky dávky prečíta `AvailableGames` a typy, ktoré zápasy
naozaj nesú (`pageGames`); typ, ktorý nesú a filter ho nemá, je hlavný typ športu a pamätá sa. **Ďalšia dávka**
žiada doložené `GAME_IDS` ∪ posledné `AvailableGames` ∪ hlavné typy; všetky stránky jednej dávky žiadajú tie
isté typy, stiahnutý typ sa prestane žiadať. Šport bez `GAME_IDS` (nový z katalógu) má prvú dávku bez `GameIds`
– server vráti hlavný trh a z neho sa hlavný typ naučí. Syntetické „Zápasy“ 18446744073709551517 (uint64)
server v `GameIds` odmietne (HTTP 400), preto ho `availableGames()` vynechá a brána id mimo `1..2**31-1`
zamietne (`bad_game_ids`). Rozšírenie filtra nie je klasifikácia: nové typy aj športy idú do kontraktu bez
`Semantics`, kým nemajú dôkaz vyhodnotenia.

Dôkaz (produkčná karta, 12 vlastných požiadaviek po 5 s v tej istej relácii; odpovede v
`surebet-scanner-evidence/synottip-coverage-20261129/probe1`): so zjednotenými `GameIds` všetkých 8
športov (futbal 162 + 19, hokej 48, basketbal 67, …) mal **každý zo 923 zápasov presne `DetailCount`
trhov** (futbal prvá stránka 500/500, ostatné športy celé), a štyri detaily `GetWebStandardEventExt`
(futbal, hokej, tenis, basketbal) mali tú istú množinu trhov aj výberov ako zoznam. `DetailCount` počíta
jednotlivé `Detail` (čiary), nie `Game`. Detail zápasu preto pri týchto `GameIds` nič nepridá a zberač
ho nežiada; `synottip_details: true` ho stále vie zapnúť pre plánované zápasy (`wanted`/`hot`).

SynotTip stránkuje: `Top = synottip_page_size` (predvolene 100), ďalšia stránka sa pýta cez
`Skip += počet zápasov stránky`, najviac `synottip_max_pages` (predvolene 20) strán; koniec je
kratšia/prázdna stránka alebo `Skip >= UnpaginatedEventCount` (archív `synottip.js:278-302`,
`synottip.js:312`). Veľkosť: futbal 500 zápasov so všetkými typmi = 16,5 MB odpovede a 4,9 s na strane
servera, preto 200 na stránku (~6,6 MB; strop odpovede vo `fetchExpression` je 16 MB).
**From/To** sa pri predvolenom zbere Synottipu neposiela: natívna požiadavka stránky ho nemá
(archív `synottip.js:30`). Tipos si svoj filter ponecháva bez zmeny. P1 (1. 12. 2026) preukázal,
že Synottip rešpektuje 24-hodinové okno vo futbale; správanie iných športov zatiaľ nemáme doložené.

Brána skladá stránky jednej dávky podľa `(CategoryID, pass)` z tela uploadu
`{CategoryID, Skip, Top, page, pass}`: `Skip` musí nadväzovať, duplikát zápasu medzi stránkami sa
počíta a platí novší capture. Odstrániť zápasy, ktoré v dávke neboli, smie iba **ukončená** dávka
(kratšia/prázdna stránka alebo `Skip` po `UnpaginatedEventCount`) bez diery a bez rozdielu proti
deklarovanému počtu. Neukončená dávka (plný počet strán, chýbajúca stránka, prerušenie, starší
zberač bez `Skip`) nič neodstraňuje a hlási `Coverage.complete=False` + medzeru v `gaps`
(`cdp_source._events`/`_drop_missing`/`_gaps`). Dôkaz úplnosti je **len** deklarovaný počet
`UnpaginatedEventCount` na tej istej stránke, ktorá dávku ukončuje: počet z predošlej stránky
nepotvrdzuje obsah poslednej, takže zmiešaná dávka (počet na prvej strane, kratšia stránka bez neho)
sa neuzatvára a nič neodstraňuje. Explicitná nula naopak znamená úplný prázdny zoznam a odstrániť smie
(`test_cdp_source_page_without_declared_count_never_removes`,
`test_cdp_source_mixed_pass_needs_count_on_closing_page`). Dôsledok pre prvý ostrý beh: keby server
posielal počet len na prvej stránke, viacstránkové športy (futbal > 500 zápasov) budú hlásiť
`complete=False` s pomenovanou medzerou a nič neodstránia – viditeľné a bezpečné, nie tiché mazanie.
Nové/zrušené zápasy = rozdiel medzi zoznamami. `Coverage.complete` hodnotí poslednú **ukončenú** dávku
každého športu: bežiaca bezchybná dávka po úplnej predošlej pokrytie nezhorší (zber beží nepretržite, takže
dávka niektorého športu beží takmer vždy), neukončená (prerušená) dávka ho zhorší, kým ďalšia nedobehne úplne.
Trvalosť je ohraničená: zápas začatý viac než 6 h pred najnovším capture sa zo stavu odreže
(`removed`) a začaté zápasy sa neplánujú na detail (`cdp_source._prune`/`plan`; horizont = čas
posledného capture, nie hodiny steny).

### F2 – voliteľné filtrované kolo pre všetky kategórie

`synottip_f2_sports` v nastaveniach automatu je predvolene prázdne. Enable = pridať CategoryID do tabuľky;
config sa číta len pri štarte automatu (jeden reštart automatu, bez reštartu prehliadača). Každá kategória
sa strieda samostatne: futbal 28 je jediný šport s P1 dôkazom From/To (1. 12. 2026, jedna filtrovaná stránka
24 h, 100 zápasov v okne / 0 mimo). Ostatné kategórie z katalógu (2 tenis, 5 basketbal, 30 kriket, 31 hokej,
32 baseball, 33 austrálsky futbal, 34 rugby, 35 box, 36 MMA, 41 volejbal, 42 šípky, 43 stolný tenis, 44 futsal,
45 americký futbal, 48 Formula 1, 52 plochá dráha, 53 snooker, 54 hádzaná, 59 golf, 60 biatlon, 63 vodné pólo,
65, 66, 85 bandy, 97 e-športy, 138 šach, 215 eBasketbal) musia prejsť rovnakou kontrolou samostatne.
Pokus nahrádza plánované kolo; nepridáva sondu mimo normálneho zberu.

Pred prvým filtrovaným kolom danej kategórie musí dobehnúť jej vlastné nezfiltrované kolo s konzistentnými
počtami a jedinečnými ID. Brána musí potvrdiť presné ID tohto kola pre TÚTO kategóriu cez `full_pass`
v existujúcom pláne (`plan.full_pass.synottip[CategoryID]`); zaradenie uploadu do fronty nie je potvrdenie.
Plán sa nedá zameniť medzi kategóriami: každá má vlastné potvrdenie a vlastný termín plného kola.
Obnova po reštarte: stav je len v pamäti procesu, reštart začína plným kolom pre každú kategóriu.

Fallback signály (fail close, žiadne zvýšenie TTL ani limitov):
- chýbajúce/discordantné `full_pass` pre túto kategóriu, neúplné kolo, prerušenie, diera v Skip,
  zmena `UnpaginatedEventCount`, duplicitné ID, zápas mimo 72-hodinového okna, chýbajúci/neoveriteľný
  `Date.Value`, neplatné ID, špatný koreň stromu (stromová kategória nesedí s CategoryID) → ďalšie kolo
  plné; filtrovaná stránka, ktorá neprešla kontrolou, sa nikdy neposiela na bránu;
- HTTP 400 na filtrované kolo = server filter pre TÚTO kategóriu nepodporuje: žiadny 30-min stop,
  žiadny prístupový zákaz, kategória ostáva plná do reštartu (auto-clear by spôsobil ping-pong
  plné/filtrované pokusy). Terminálny STOP pri 401/403/407/429 či výzve sa nemenia (žiadna obnova relácie);
- nezdravý regulátor, neznáme trvanie aktívnej kategórie alebo nedostatočná rezerva do 300 s → plné;
- oneskorená filtrovaná stránka staršia než posledné úplné kolo kategórie sa ignoruje (nevzkriesi
  odstránený zápas). Legitímne odstránenie/presun zápasu je dôvod pre plné kolo, nikdy pre filtrované mazanie.

Brána drží filtrované stránky bokom, kým neprejdú všetky. Kontroluje rozsah trhov (`GameIds`), koreň stromu,
súvislé `Skip`/`Top`, konzistentný `UnpaginatedEventCount`, jedinečné ID a `DetailCount` každého zápasu.
Každý ešte nezačatý zápas z plného kola, ktorý spadá do `[začiatok kola, začiatok + 72 h)` v UTC,
musí byť doručený. Chýbajúci či presunutý zápas znamená plný zber, nie odstránenie. Filtrované
kolo nemení stav pokrytia kategórie a nepotvrdzuje nejestvujúce pozorovania ani nepredlžuje TTL.
Brána hlási výsledok (`filtered_pass`) pre presné zdrojové plné kolo. Po zamietnutí sa kategória
vráti na plné kolá do reštartu.

Spoločný sériový plánovač: tempo nemusí dosiahnuť `initial_rps`. F2 vyžaduje zdravú vzorku regulátora
(aspoň 20 požiadaviek, ≥98 % úspešnosť, p95 pod hranicou brzdy), bez pauzy.
Pre všetky aktívne kategórie vrátane tých mimo F2 odhadne trvanie plného obehu:
pre každú berie väčšie z posledného trvania a počtu strán × (`margin / current_rps` + p95 odozvy).
K súčtu pripočíta jeden katalóg; ak je `list_sec` alebo posledný odstup v kategórii dlhší, použije ten.
Bez čerstvého merania niektorej kategórie alebo pri zapnutých samostatných detailoch sa zbiera plne.

Termín plného kola je `last_full.start + TTL` mínus odhad jeho trvania a jeden HTTP timeout.
Pred každou filtrovanou stránkou plánovač znova overí zdravie a rezervu pre zostávajúce strany
aj najbližší termín plného kola; pri skrátení rezervy uprednostní plný zber. Na bráne sa nič nemení.

Telemetria: automat `state().f2` ukazuje pokusy, dôvody nedokončenia a potvrdenie brány po kategóriách.
Brána `status().f2` počíta úplné, čiastočné a filtrované kolá, návraty a dôvod odmietnutia.

Prechod a návrat (gateway-first):
1. nasadiť bránu (chápe `full_pass` aj staré uploady bez From/To);
2. pridať CategoryID do `synottip_f2_sports`, reštartovať automat (jediný potrebný reštart);
3. potvrdiť, že každá kategória má vlastné `full_pass` a strieda plné → filtrované.
Návrat (collector/config first, potom gateway): vyprázdniť `synottip_f2_sports`, reštartovať automat
(alebo vrátiť pôvodný automat), potom až bránu. Konfigurácia bez zoznamu používa plné kolá.

## Transport a protokoly

Dva diely: (1) zber v izolovanom kontexte Chrome. Skripty stránky sú zakázané pred navigáciou. Každý potrebný POST na pôvod stránky vrátane úvodnej anonymnej relácie prejde tým istým rozpočtom; odpovede sa posielajú na
bránu ako `{url, body, data: {ReturnValue}, captured_at}`; `body` zoznamu nesie
`{CategoryID, Skip, Top, page, pass, GameIds}` (F2 namiesto `page, pass` posiela `From, To`), `body` detailu len `{EventID}`; (2) prevod v `cdp_source.py` –
protobuf base64 `ReturnValue` rozbaľuje zdieľaný dekóder `surebet.bookmakers.tipos.api.decode`/
`walk` (schéma prepísaná z `app.min.js` webu). Previdávkovanie, brána ani Scanner žiadne
prihlasovanie nevykonávajú.

**Relácia.** Po potvrdení hlavného dokumentu zberač raz požiada `GetLiveInitData` o anonymnú PREMATCH reláciu (`CZ-I`, `LanguageID=17`, `AppType=1`). Nepreberá poverenia stránky, neprihlasuje sa a nerieši výzvy. Vydaný kľúč používa iba na tej istej karte. Nie je v uploadoch ani diagnostike. Ak ho server nevydá alebo odmietne, zber skončí bez žiadosti o nový kľúč.

**Štruktúra trhov.** Zápas je úplný len s dôkazom: počet jeho trhov sa rovná natívnemu `DetailCount`
(zoznam aj detail rovnako). Úplné pozorovanie je pre množinu trhov autoritatívne – trh, ktorý stávkovka
stiahla, zmizne. Neúplný zoznam (prvá dávka po štarte so statickými `GAME_IDS`, nový typ v ponuke)
**nesmie zahodiť trhy** z predošlého úplného pozorovania: zhodné trhy sa obnovia, ostatné ostávajú so svojimi
časmi (`Market.observed_at`) a vlastným `confirmed_at` do vypršania `max_age` – žiadna vymyslená čerstvosť.
Brána to hlási v `Coverage.gaps` (počet zápasov bez dôkazu úplnosti) a v `status()['held_markets']`
(`requested_games`, `available_games`, `detail_priority` nesú dôkaz o typoch trhov). Dávka je úplná len
pri **presnom** počte deklarovaných zápasov a staršia (znova doručená) dávka nesmie odstrániť novšie
pozorovanie. `collect()` skladá token zápasu pre `BatchBuilder` len pri zmenenom zápase (brána volá
`collect()` každú sekundu; pri ~300 tis. výberoch by plné porovnanie stálo ~0,15 s CPU zakaždým).

**Tempo a zákazy.** Autoritatívna centrálna konfigurácia nastaví nezávislý regulátor SYNOTtipu najviac na 10 req/s (potvrdenie operátora, 6. 12. 2026). Nižší plánovaný strop má prednosť; bez centrály je maximum 1 req/s. Uložené tempo, pauzy aj adaptačné okná ostávajú zachované. 5xx a `Retry-After` predlžujú pauzu.
`demand` (rast tempa) sa hlási len pri materiálnom meškaní (aspoň 3 splatné ciele;
`workload` v stave) – prázdny beh tempo nezvyšuje. Pri HTTP 403/407/429 a pri overovacej stránke
(HTML alebo `CF-Mitigated: challenge`) sa zber ZASTAVÍ – miestny 30 min stop je len spodná hranica
(dlhší `Retry-After` platí) a brána dostane `__surebet_blocked`, teda trvalý miestny zákaz; obnovu
povoľuje operátor. **Nič sa neopakuje a stránka sa NEnačítava znova**; diagnostika je len stav
(`HTTP 403`, `HTTP challenge`), nikdy telo odpovede či kľúč. Brána
označí zdroj `denied`/`rate_limited`/`challenge` a zdroj sa neexportuje – žiadne opakovanie ani
obchádzanie. Pred otvorením karty `tiposLoop` čaká, kým nevyprší `blockedUntil` alebo pauza
`adaptive_rate.backoff` (`collectorState.paused()`), takže sa karta po zákaze ani počas pauzy
z `Retry-After` znova neotvára.

**HTTP 401 = terminálny zákaz ako 403/407/429/overovacia stránka** (rozhodnutie prevádzky 5. 12. 2026).
Žiadne preskočenie, žiadna obnova relácie, žiadne nové načítanie stránky, žiadne opakovanie – ani pri
relácii, ktorá predtým úspešne odpovedala. Prvá 401 (kedykoľvek v živote relácie, aj v strede stránkovanej
dávky) ukončí zber: 30 min stop, tempo na 75 %, hlásenie `__surebet_blocked` a ďalšia požiadavka sa už
neodošle; obnovu povoľuje operátor. Historické pozorovanie (zostáva ako história, nie ako pravidlo):
29. 11. 2026 backend SynotTipu vracal sporadické HTTP 401 aj natívnym požiadavkám stránky s platným
anonymným kľúčom (`GetWebHomeData` hneď po `GetLiveInitData`, `getServerTime`; všeobecná WCF chyba bez
`WWW-Authenticate`), kľúč potom platil ďalej a natívna aplikácia na 401 nereagovala. Predchádzajúci zberač
(`on401()`/`renew()`, do 5. 12. 2026) ojedinelú 401 overenej relácie preskočil a po tretej reláciu obnovil
novým načítaním stránky; táto výnimka je z kódu odstránená a vymierené správanie je terminálne pre Tipos
aj SynotTip. Ani nepriehľadné `Result != 1` nie je povolenie obnoviť kľúč; zber ostane zastavený.

Automat zapisuje pri skutočnej upstream 401 stručný kontext do denníka a posledný výskyt do
`last_upstream_401` svojho stavu. `last_success` je posledná úspešná odpoveď toho istého
endpointu v aktuálnej inštancii zberača; `null` znamená, že taká odpoveď chýba.
Záznam neobsahuje telo, token ani cookies. Samotný status nepreukazuje chýbajúce prihlásenie.

## Úvodný stav a priebežné aktualizácie

Žiadny natívny update stream: snímky zoznamov + detaily. `cdp_source` drží prijatý stav a
skladá delty cez `BatchBuilder`; `resync()` zmení ďalšiu dávku na snapshot. `confirmed_at` =
`captured_at` konkrétneho trhu, nie čas spracovania dávky. V zjednotenom režime je kandidátska TTL 300 s;
v legacy režime je natívna TTL 360 s. Bez prijatej odpovede je zdroj `Health(False, "syncing")`.
Potvrdenie jedného trhu nepredlžuje platnosť susedných trhov.

## Prečo táto stratégia

Natívna vetva (`feat/synottip-ingestion`, `api.py`/`adapter.py`/`live_hub.py`) vyvinula vlastného
natívneho klienta vrátane SignalR LIVE hubu. Spoločný živý beh tejto vetvy skončil **odmietnutím
prístupu** (access denial; pozri VERIFICATION.md vetvy a `INTEGRATION.md` vetvy: „Nasadenie zatiaľ
neodporúčame. Reálny spoločný beh skončil odmietnutím prístupu“). Historický CDP transport ani
fungujúca Mirova aplikácia nie sú oprávnením pre náš server. Kým nie je potvrdený povolený zdroj,
trasa a limit, automat pre SYNOTtip nezapínať; nepoužiť cudziu reláciu ani náhradnú proxy.
Pri odmietnutí sa zachová prístupový STOP. LIVE hub sa nenasadzuje.

## Znovupoužité spoločné komponenty

Dekóder protobuf (`surebet.bookmakers.tipos.api`), plán a uploady (`tools/bet365-cdp/tipos.mjs`,
`main.mjs` `tiposLoop`), `BatchBuilder`, `/odds/v1`, `wire.RemoteAdapter`, evidence a
inspector. Špecifické pre balík zostáva mapovanie (`mapping.py`, Synottip pravidlá) a
`cdp_source` (identita `synottip`, host `synottip.sk`).

**Revalidácia (C4):** brána môže počkať na nový bežný vstup bez dodatočnej požiadavky stávkovke
(pasívna cesta). Aktívna cesta je v zberači implementovaná (`verifyFixture`/`createVerifyPoller`
v `tipos.mjs`, offline testy v `test-tipos.mjs` vrátane replayu voči reálnym záznamom detailov):
položku z `GET /api/ingest-verify` vybaví cieleným detailom `GetWebStandardEventExt` cez ten istý
regulátor a ten istý sériový rozpočet (fail-closed strop 1/s, dedup letu detailu podľa `EventID`),
výsledok hlási na `POST /api/ingest-verify-result`. ok platí len pre čerstvé pozorovanie obsahujúce
žiadané trhy aj výbery konkrétneho zápasu (zhoda natívneho `Event.Id` s `EventID` požiadavky, prítomnosť
všetkých `market_ids`/`selection_ids`); cudzí detail, chýbajúci trh či výber alebo meškanie za lehotu =
neúspech s dôvodom, nahrávka ide na bránu rovnakou cestou ako bežný zber a brána ju tiež validuje sama.
Aktivácia vyžaduje, aby brána pre synottip verify položky zverejňovala (namiesto hardcoded pasívneho
režimu) a `main.mjs` zberačovi odovzdal `api`; dovtedy ostáva revalidácia pasívna a verify poller je nečinný.
Pri vynútenom overení musí mať každý požadovaný trh dôveryhodné potvrdenie
novšie než začiatok požiadavky a obsahovať požadované výbery. Iný trh toho istého zápasu,
starý kurz ani ACK fronty nestačia. Bez dôkazu v lehote sa príležitosť nepotvrdí.
Pri detaile musí byť pred prvým zápisom preukázaná zhoda jedného natívneho `Event.Id` s `EventID` požiadavky. Prázdny, viacnásobný alebo cudzí detail nesmie meniť ponuku ani ukončiť PREMATCH iného zápasu.

## Mapovanie na kontrakt

Identita: natívne `Event.Id` ako `Fixture.id` (Synottip, nie Tipos – most ich nikdy nespája),
detail `Detail.ID` ako `Market.id`, natívny typ = číslo pred „d“ v `Game.ID` (semantika v
`mapping.py` pri každom type s dôkazom z herného plánu SYNOTtip). Trojcestný handicap
(„Handicap a:b“, čiara domácich a − b, remíza = nerozhodný stav po čiare), polčasové rodiny
(68/70/71/81/85/89/90/91/169/487) a kombinácie 1X2 × počet gólov (44/484/485) majú dôkaz aj
v tabuľke COVERAGE.md „Sémantika trhov“ vrátane testov. Šport: ľudské meno z katalógu
(`Futbal → soccer`, `Hokej → icehockey`, ...; e-varianty a ostatné sa zbierajú bez športu scannera).
Režim a skutočnú kandidátsku TTL hlási `status()` ako `freshness_mode` a `candidate_ttl_sec`.

`StatisticsExternalId` a `ExternalID` sa prenášajú v `refs` ako
`synottip-statistics` a `synottip-live-external`. Sú to oddelené zdrojové
priestory; zhoda čísla s Tiposom ani zhoda naprieč fázami nie je overením.

## Konfigurácia, spustenie, testy

Scanner číta vzdialené dávky z brány: `BOOKMAKERS=synottip`, `INGEST_REMOTE=synottip=http://127.0.0.1:8780`
(alebo predvolená `CDP_GATEWAY_URL=http://127.0.0.1:8780`), voľiteľný `INGEST_REMOTE_TOKEN`.
Príkaz štartu zberača na serveri: `node tools/bet365-cdp/main.mjs` (SUREBET_NAME=prematch,
sites vrátane synottip) + `python -m surebet.cdp_gateway serve --host 127.0.0.1 --port 8780 --sites synottip`.
Nastavenia zberača (`config.json`): `synottip_page_size` (predvolene 100, 1–1000),
`synottip_max_pages` (predvolene 20, 1–30), `synottip_rps` (pôvodné tempo, 0,2–10), `synottip_list_sec`,
`synottip_sports` (len doložené športy stránky), `synottip_full`, `synottip_details` (predvolene vypnuté);
adaptívne tempo: `synottip_hard_max_rps` (jediná cesta, ako povoliť tempo nad `synottip_rps`),
`synottip_initial_rps`, `synottip_adaptive_ceiling_rps`, `synottip_rate_window_sec` (adaptive-rate.mjs).
Bez týchto kľúčov platí pôvodné tempo a strop – obálka sa nemení.
Testy: `W/venv/bin/python -m surebet.bookmakers.synottip.tests`; brána /odds/v1:
`http://127.0.0.1:8780/odds/v1`.

## Ladenie

`python -m surebet.ingestion status` (zdroj `prematch`, stav brány z `/api/status`), `python -m
surebet.ingestion explain synottip <id>`. `cdp_source.status()`: accepted, rejected kódy
(vrátane `bad_game_ids`), fixtures, markets, selections, športy, `passes` (posledná dávka športu:
`pass`, `pages`, `complete`), `dupes` (zápas vo viacerých stránkach), `requested_games` (GameIds,
o ktoré zberač žiadal), `available_games` (AvailableGames), `detail_priority` (ponúkané typy, o ktoré
nežiadame – priorita detailu) a `held_markets` (trhy z detailu, ktoré zoznam zatiaľ nepotvrdil), last_error. Stav karty
(`__surebet_state`, `tipos.mjs` `state()`) nesie `rps`, `adaptive_rate` (snapshot: `current_rps`,
`adaptive_ceiling_rps`, `hard_max_rps`, `backoff_until`, `last_adjustment`, `workload`),
`games` (žiadané typy trhov po športoch) a `available` (počet typov v ponuke) – kľúč relácie v ňom
nie je. Pri `denied`/`silent` treba skontrolovať automat a stránku SynotTipu (ochrana pred botmi,
relácia).

## Známe obmedzenia

Úplnosť trhov zápasu je dokázaná naživo jednou sondou (923 zápasov, 29. 11. 2026) a v prevádzke ju
brána overuje pri každom zápase (`DetailCount`); úplnosť katalógu športu potvrdzuje len ukončená dávka
s presným `UnpaginatedEventCount`. Športy sú z katalógu (každých 600 s); šport, ktorý katalóg medzitým
stiahol, sa prestane žiadať a jeho zápasy vypršia (`max_age`) a odrežú sa časom, neodstránia sa dávkou.
`UnpaginatedEventCount` je horná hranica zoznamu, nie dôkaz úplnosti pre konkrétny šport; zmena
ponuky počas viacstránkovej dávky ju ukončí ako neúplnú a nič neodstráni. Prvá dávka nového športu (alebo
po zmazaní stavu zberača) žiada iba statické `GAME_IDS`, resp. hlavný trh; úplná je až ďalšia. Nové typy
trhov a športy bez ľudského mena v `mapping.SPORTS` sú v kontrakte bez `Semantics` a bez športu scannera.
- Stránka má 100 zápasov (`synottip_page_size`): pri 200 trvala stránka futbalu so všetkými typmi 2,6–3,6 s (7,3 MB;
  pasívne CDP 30. 11. 2026, ostatné športy < 0,75 s), takže p95 okna regulátora (15 % požiadaviek = futbal) padalo do
  koša 5 000 ms nad brzdu 1,8 × baseline a tempo uviazlo na podlahe 0,25/s. Futbal má teraz 8 strán namiesto 4
  (31 namiesto 27 požiadaviek na obeh), strop `synottip_rps`/`hard_max` sa nemení.
LIVE sa nezbiera; pôvodný LIVE hub zostáva na vetve.

## Podmienka aktivácie po `d92c231`

Predvolená stratégia zostáva F2, nie dvojvrstvový experiment. Centrálne maximum je 10 HTTP/s; 0,25/1 je posledná uložená dvojica tempo/adaptívny strop, nie meranie aktívneho zberu. Presná C4 revalidácia cez udalosť musí nájsť požadovaný trh, výber a cenu; samotná odpoveď 200 nestačí. Stránka, workery, rámce aj F2 musia zdieľať jediný rozpočet. Pri skutočnom odmietnutí sa zber neobnovuje z inej trasy. [Spoločný postup overenia](../../../docs/remote-server-deployment.md#overenie-zberu-po-d92c231).
