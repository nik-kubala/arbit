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

`GetWebStandardEvents` s `GameIds` (športy 28 futbal, 31 hokej, 2 tenis, 41 volejbal; `tipos.mjs`
`SPORTS`/`GAME_IDS`) vracia zápasy športu s vybranými trhmi naraz (plná ponuka bez detailov).
SynotTip stránkuje: `Top = synottip_page_size` (predvolene 500), ďalšia stránka sa pýta cez
`Skip += počet zápasov stránky`, najviac `synottip_max_pages` (predvolene 6) strán; koniec je
kratšia/prázdna stránka alebo `Skip >= UnpaginatedEventCount` (archív `synottip.js:278-302`,
`synottip.js:312`). Tipos ostáva na jednej požiadavke `Top 1000` – jeho požiadavky sa nemenia.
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
`{CategoryID, Skip, Top, page, pass}` (JSON reťazec, brána ho parsuje), `body` detailu len
`{EventID}`; (2) prevod v `cdp_source.py` –
protobuf base64 `ReturnValue` rozbaľuje zdieľaný dekóder `surebet.bookmakers.tipos.api.decode`/
`walk` (schéma prepísaná z `app.min.js` webu). Previdávkovanie, brána ani Scanner žiadne
prihlasovanie nevykonávajú. Pri HTTP 403/429 zber na 30 min stojí (`tipos.mjs`) a brána
označí zdroj `denied`/`rate_limited` – žiadne opakovanie ani obchádzanie.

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
`synottip_max_pages` (predvolene 6, 1–30), `synottip_rps`, `synottip_list_sec`, `synottip_hours`,
`synottip_sports`, `synottip_full`, `synottip_details`.
Testy: `W/venv/bin/python -m surebet.bookmakers.synottip.tests`; brána /odds/v1:
`http://127.0.0.1:8780/odds/v1`.

## Ladenie

`python -m surebet.ingestion status` (zdroj `prematch`, stav brány z `/api/status`), `python -m
surebet.ingestion explain synottip <id>`. `cdp_source.status()`: accepted, rejected kódy,
fixtures, markets, selections, športy, `passes` (posledná dávka športu: `pass`, `pages`,
`complete`), `dupes` (zápas vo viacerých stránkach), last_error. Pri `denied`/`silent` treba
skontrolovať automat a stránku SynotTipu (ochrana pred botmi, relácia).

## Známe obmedzenia

Všetko je overené len na 1 historickom zázname (futbal detail); CDP cesta naživo neoverená.
Plné zoznamy s GameIds sa nesťahujú pre všetky športy GT (tipos.mjs SPORTS = 4 športy);
detaily len pre plánované zápasy. Stránkovanie zoznamu je hotové podľa archívu (Top 500 / 6 strán),
ale **skutočná veľkosť stránky a počet zápasov športu naživo nie sú zmerané** – prvý beh má
overiť, či stránky sedia s `UnpaginatedEventCount` (bez toho zdroj hlási `complete=False` a nič
neodstraňuje). `UnpaginatedEventCount` je horná hranica zoznamu, nie dôkaz úplnosti pre konkrétny
šport. LIVE sa nezbiera; pôvodný LIVE hub zostáva na vetve.
