# Synottip – integrácia

Adaptér: `surebet/bookmakers/synottip/` · identita `Synottip` (rodina `Synottip`) · web https://sport.synottip.sk/
Stav: overené na záznamoch (offline); živý zber je browser-dependent cez CDP automat, nie je nasadený na serveri · posledné overenie 2026-11-24
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

## Čo adaptér zbiera

PREMATCH: všetky športy, zápasy a trhy, ktoré príde CDP automat (`tools/bet365-cdp/main.mjs`,
sites `synottip` – samostatný `TiposCollector` zo `SITES.synottip` v `tipos.mjs`). Zoznamy športov
(`GetWebStandardEvents {CategoryID}`) a detaily zápasov (`GetWebStandardEventExt {EventID}`).
LIVE sa nezabiera (`info.live=False`): CDP automat LIVE pre Synottip nestačí. Všetky trhy a výbery
idú do kontraktu; význam (`Semantics`) má len trh s dôkazom vyhodnotenia (`mapping.RULES`
podľa herného plánu SYNOTtip 2026 č. 000347/2026).

## Objavovanie zápasov a trhov

`GetWebStandardEvents` s `GameIds` (športy 28 futbal, 31 hokej, 2 tenis, 41 volejbal, 5 basketbal,
54 hádzaná, 43 stolný tenis, 97 e-športy; `tipos.mjs` `SPORTS`/`SITE_SPORTS`/`GAME_IDS`) vracia zápasy
športu s vybranými trhmi naraz (plná ponuka bez detailov). Rozsah je len z dôkazov: športy a čísla
športov z archívu `assets/nike-synottip-scraper` (`SPORTS`, `platformMarkets.js`), typy trhov
basketbalu 19/13/182 z `mapping.RULES` (doložené pravidlá), ostatné typy pre futbal/hokej už z
pôvodného zberu. Tipos ostáva na pôvodných 4 športoch a pôvodných typoch – jeho požiadavky sa nemenia.
Konfigurácia `synottip_sports` filtruje len na pre Synottip doložené športy (neznámy alebo nedoložený
šport sa nezbiera).
**AvailableGames** (pole 2 odpovede, `GameFilterItem{Id, Name}`) sa čítajú ako dôkaz ponuky športu:
zberač ich zapíše do stavu (`available`), raz ich ohlási a brána ich porovná so žiadanými `GameIds` –
typ, ktorý šport ponúka a my ho nežiadame, pomenuje v `Coverage.gaps`. `GameIds` sa NEROZŠIRUJÚ:
`AvailableGames` obsahuje syntetické „Zápasy“ 18446744073709551517 (uint64), ktoré server v `GameIds`
odmietne (HTTP 400), a nový typ trhu nemá dôkaz vyhodnotenia. Id mimo rozsahu `1..2**31-1` preto
brána v tele dávky zamietne (`bad_game_ids`) a do `GameIds` sa nikdy nedostane.
Ponuka sa využíva na **získanie**, nie na rozšírenie filtra: zápasy športu, ktorý hlási typ trhu,
o ktorý nežiadame, dostanú prednostný detail (`cdp_source.plan()`, najviac `PRIORITY_MAX = 20` na plán –
20 s pruh namiesto 60 s); `hot` (6 s pruh pre zápasy blízko surebetu) sa nemení, takže počet požiadaviek
nerastie. Detail môže tie trhy priniesť bez toho, aby sa neznáme id poslalo v `GameIds`.
SynotTip stránkuje: `Top = synottip_page_size` (predvolene 500), ďalšia stránka sa pýta cez
`Skip += počet zápasov stránky`, najviac `synottip_max_pages` (predvolene 6) strán; koniec je
kratšia/prázdna stránka alebo `Skip >= UnpaginatedEventCount` (archív `synottip.js:278-302`,
`synottip.js:312`). **From/To sa pre Synottip neposiela** – natívna požiadavka stránky ho nemá
(archív `synottip.js:30`); Tipos si ho necháva (`tipos_list_sec`/`tipos_hours` bez zmeny).
Detaily (`GetWebStandardEventExt`) sa žiadajú len pre zápasy z plánu (`wanted`/`hot` – zápasy blízko
surebetu každých 6 s, prvých 60 každých 20 s, ostatné 60 s; `tipos.mjs` `ids(kind)` číta
`plan[kind]['synottip']`, ktoré tvorí `cdp_source.plan()`).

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
Nové/zrušené zápasy = rozdiel medzi zoznamami.
Trvalosť je ohraničená: zápas začatý viac než 6 h pred najnovším capture sa zo stavu odreže
(`removed`) a začaté zápasy sa neplánujú na detail (`cdp_source._prune`/`plan`; horizont = čas
posledného capture, nie hodiny steny).

## Transport a protokoly

Dva diely: (1) zber v prehliadači – stránka SynotTipu vykonáva POST požiadavky vlastným fetchom,
relácia z jej vlastnej prevádzky (anonymný token, `LanguageID=17`), odpovede sa posielajú na
bránu ako `{url, body, data: {ReturnValue}, captured_at}`; `body` zoznamu nesie
`{CategoryID, Skip, Top, page, pass, GameIds}`, `body` detailu len `{EventID}`; (2) prevod v `cdp_source.py` –
protobuf base64 `ReturnValue` rozbaľuje zdieľaný dekóder `surebet.bookmakers.tipos.api.decode`/
`walk` (schéma prepísaná z `app.min.js` webu). Previdávkovanie, brána ani Scanner žiadne
prihlasovanie nevykonávajú.

**Relácia.** Anonymný token vydá stránke jej vlastná úvodná požiadavka (`GetLiveInitData`) a stránka
ho posiela vo svojich požiadavkách; `main.mjs` `tiposLoop` ho číta len z jej skutočnej prevádzky
(`Network.requestWillBeSent`, `tokenOf`) a používa ho výhradne v tej istej stránke. Token sa nikam
neukladá ani neloguje: nie je v `body` uploadov, v `__surebet_state` ani v súbore stavu; vlastné
požiadavky zberača sa z odpočúvania vylučujú (`isOurs`), takže token sa nedá „naučiť“ z nás.
Keď API prestane kľúč prijímať (`Result != 1`), stránka sa po troch odmietnutiach za sebou načíta
znova a dostane nový token.

**Štruktúra trhov.** Zoznam s `GameIds` nesie len žiadané typy trhov; **nesmie preto zahodiť trhy**
z posledného detailu: zhodné trhy sa obnovia, ostatné ostávajú so svojimi časmi (`Market.observed_at`)
a vlastným `confirmed_at` do vypršania `max_age` – žiadna vymyslená čerstvosť. Detail nahradí množinu
trhov len vtedy, keď je úplný podľa natívneho `DetailCount`; inak sa tiež skladá. Brána to hlási v
`Coverage.gaps` a v `status()['held_markets']` (`requested_games`, `available_games`, `detail_priority`
nesú dôkaz o typoch trhov). Dávka je úplná len pri **presnom** počte deklarovaných zápasov a staršia
(znova doručená) dávka nesmie odstrániť novšie pozorovanie.

**Tempo a zákazy.** Jeden regulátor `AdaptiveRate` (adaptive-rate.mjs) na stránku: pôvodné tempo
`synottip_rps` (predvolene 5/s) je `initial`, rast nad neho povoľuje len explicitné
`synottip_hard_max_rps`; 5xx a `Retry-After` predlžujú pauzu (`backoff`), tempo sa učí z chýb a
latencie. `demand` (rast tempa) sa hlási len pri materiálnom meškaní (aspoň 3 splatné ciele;
`workload` v stave) – prázdny beh tempo nezvyšuje. Pri HTTP 403/407/429 a pri overovacej stránke
(HTML alebo `CF-Mitigated: challenge`) sa zber ZASTAVÍ – miestny 30 min stop je len spodná hranica
(dlhší `Retry-After` platí) a brána dostane `__surebet_blocked`, teda trvalý miestny zákaz; obnovu
povoľuje operátor. **Nič sa neopakuje a stránka sa NEnačítava znova**; diagnostika je len stav
(`HTTP 403`, `HTTP challenge`), nikdy telo odpovede či kľúč. Brána
označí zdroj `denied`/`rate_limited`/`challenge` a zdroj sa neexportuje – žiadne opakovanie ani
obchádzanie. Pred otvorením karty `tiposLoop` čaká, kým nevyprší `blockedUntil` alebo pauza
`adaptive_rate.backoff` (`collectorState.paused()`), takže sa karta po zákaze ani počas pauzy
z `Retry-After` znova neotvára.

**HTTP 401 = ojedinelé odmietnutie, nie koniec relácie** (29. 11. 2026, produkcia proxmox2). Backend
SynotTipu vracia sporadické HTTP 401 aj natívnym požiadavkám stránky s platným anonymným kľúčom:
`GetWebHomeData` hneď po úspešnom `GetLiveInitData` a `getServerTime` (2 z 55 za 29 min) dostali 401,
ďalšie natívne požiadavky s tým istým kľúčom prešli (`Result` 1) a kľúč platil ešte hodinu po načítaní
stránky aj 41 min po 401 nášho zberača. Telo 401 je všeobecná WCF chyba (`jsonerror`, „There was an
error processing the request.“) bez `WWW-Authenticate`. Natívna aplikácia na HTTP 401 nereaguje; reláciu
obnovuje iba pri `Result` `SessionExpired` (3) načítaním stránky (nový `GetLiveInitData`). Zberač
(`on401()` v `tipos.mjs`) preto pri 401 neposiela `__surebet_blocked`: stránka, ktorá už odpovedala,
ojedinelú 401 preskočí a pokračuje tým istým kľúčom (najviac 2 po sebe; výsledok `transient`, takže
častejšie 401 brzdia tempo). Tretia 401 po sebe alebo 401 skôr než prvá úspešná odpoveď stránky = obnova
relácie: starým kľúčom už nič nežiada, `run()` vráti `page` a `tiposLoop` stránku načíta znova a nový kľúč
prečíta z jej vlastnej prevádzky. Obnova je ohraničená (`renew()`): najviac 6 za hodinu (`renewals`
v `synottip-state.json`) a stránka otvorená obnovou, ktorá odmietne skôr než prvou úspešnou odpoveďou
(`fresh401`), alebo vyčerpaný limit = pôvodný terminálny stop (`auth_required`, obnovu povoľuje
operátor). Tipos 401 ostáva terminálny – sporadické 401 tam doložené nie sú.

## Úvodný stav a priebežné aktualizácie

Žiadny natívny update stream: snímky zoznamov + detaily. `cdp_source` drží prijatý stav a
skladá delty cez `BatchBuilder`; `resync()` zmení ďalšiu dávku na snapshot. `confirmed_at` =
`captured_at` odpovede (čas fetchu CDP automatom), `max_age` = 360 s (natívna vetva:
prematch_age = 2 × 180 s cycle). Zdroj bez prijatej odpovede je `Health(False, "syncing")`;
po vypršaní `max_age` scanner kurzy zavrhnúť.

## Prečo táto stratégia

Natívna vetva (`feat/synottip-ingestion`, `api.py`/`adapter.py`/`live_hub.py`) vyvinula vlastného
natívneho klienta vrátane SignalR LIVE hubu. Spoločný živý beh tejto vetvy skončil **odmietnutím
prístupu** (access denial; pozri VERIFICATION.md vetvy a `INTEGRATION.md` vetvy: „Nasadenie zatiaľ
neodporúčame. Reálny spoločný beh skončil odmietnutím prístupu“). Nová prevádzka preto nasleduje
hlavný zberač: plne automatický CDP automat v bežnom (nevloženom, anonymnom) profil, ktorý číta
ponuku cez vlastnú stránku SynotTipu, prevádzku riadi server a prevod robí brána. Pri odmietnutí
prístupu (403/429/challenge) v tejto ceste brána zastaví daný site (`denied`/`rate_limited`/
`challenge` stav v pláne) a zdroj sa neexportuje – žiadny tichý zber ani obchádzanie ochrany.
LIVE hub (`live_hub.py`) zostáva len na vetve, v tomto W sa nenasadzuje.

## Znovupoužité spoločné komponenty

Dekóder protobuf (`surebet.bookmakers.tipos.api`), plán a uploady (`tools/bet365-cdp/tipos.mjs`,
`main.mjs` `tiposLoop`), `BatchBuilder`, `/odds/v1`, `wire.RemoteAdapter`, evidence a
inspector. Špecifické pre balík zostáva mapovanie (`mapping.py`, Synottip pravidlá) a
`cdp_source` (identita `synottip`, host `synottip.sk`).

## Mapovanie na kontrakt

Identita: natívne `Event.Id` ako `Fixture.id` (Synottip, nie Tipos – most ich nikdy nespája),
detail `Detail.ID` ako `Market.id`, natívny typ = číslo pred „d“ v `Game.ID` (semantika v
`mapping.py` pri každom type s dôkazom z herného plánu SYNOTtip). Trojcestný handicap
(„Handicap a:b“, čiara domácich a − b, remíza = nerozhodný stav po čiare), polčasové rodiny
(68/70/71/81/85/89/90/91/169/487) a kombinácie 1X2 × počet gólov (44/484/485) majú dôkaz aj
v tabuľke COVERAGE.md „Sémantika trhov“ vrátane testov. Šport: ľudské meno z katalógu
(`Futbal → soccer`, `Hokej → icehockey`, ...; e-varianty a ostatné sa zbierajú bez športu scannera).
`confirmed_at = captured_at`, `max_age = 360 s` (pozri vyššie).

`StatisticsExternalId` a `ExternalID` sa prenášajú v `refs` ako
`synottip-statistics` a `synottip-live-external`. Sú to oddelené zdrojové
priestory; zhoda čísla s Tiposom ani zhoda naprieč fázami nie je overením.

## Konfigurácia, spustenie, testy

Scanner číta vzdialené dávky z brány: `BOOKMAKERS=synottip`, `INGEST_REMOTE=synottip=http://127.0.0.1:8780`
(alebo predvolená `CDP_GATEWAY_URL=http://127.0.0.1:8780`), voľiteľný `INGEST_REMOTE_TOKEN`.
Príkaz štartu zberača na serveri: `node tools/bet365-cdp/main.mjs` (SUREBET_NAME=prematch,
sites vrátane synottip) + `python -m surebet.cdp_gateway serve --host 127.0.0.1 --port 8780 --sites synottip`.
Nastavenia zberača (`config.json`): `synottip_page_size` (predvolene 500, 1–1000),
`synottip_max_pages` (predvolene 6, 1–30), `synottip_rps` (pôvodné tempo, 0,2–10), `synottip_list_sec`,
`synottip_sports` (len doložené športy stránky), `synottip_full`, `synottip_details`;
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

Všetko je overené len na 1 historickom zázname (futbal detail); CDP cesta naživo neoverená.
Plné zoznamy s GameIds sa pre Synottip pýtajú pre všetkých 8 doložených športov (`SITE_SPORTS`),
detaily len pre plánované zápasy. Stránkovanie zoznamu je hotové podľa archívu (Top 500 / 6 strán),
ale **skutočná veľkosť stránky a počet zápasov športu naživo nie sú zmerané** – prvý beh má
overiť, či stránky sedia s `UnpaginatedEventCount` (bez toho zdroj hlási `complete=False` a nič
neodstraňuje). `UnpaginatedEventCount` je horná hranica zoznamu, nie dôkaz úplnosti pre konkrétny
šport. Vypustené From/To tiež nie je zmerané naživo: počet zápasov a strán môže byť väčší než
v 32-hodinovom okne Tiposu, preto strop `synottip_max_pages` (6) môže šport ukončiť ako neúplný –
zdroj to hlási, nič neodstraňuje. `AvailableGames` slúžia ako dôkaz ponuky, medzera v bráne a ohraničená priorita detailov,
nie ako rozšírenie `GameIds` (syntetické „Zápasy“ by server odmietol a nový typ nemá dôkaz
vyhodnotenia). e-športy (šport 97) sa zbierajú len hlavným typom trhu (2) a bez športu scannera
(`mapping.SPORTS` nemá doložené ľudské meno kategórie). LIVE sa nezbiera; pôvodný LIVE hub zostáva
na vetve.
