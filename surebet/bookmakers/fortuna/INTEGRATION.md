# Fortuna – integrácia

Adaptér: `surebet/bookmakers/fortuna/` · identita kurzov `FortunaSK` (rodina `Fortuna`) · web https://www.ifortuna.sk
Stav: overené na záznamoch, lokálnych mockoch aj autorizovaným natívnym PREMATCH/LIVE CLI s Odds Inspector · posledné reálne overenie 18. 11. 2026: R9 a 19,5-minútový beh bez prehliadača; podrobné počty a obmedzenia vo `VERIFICATION.md`. Historická diagnóza behu zo 17. 11. zostáva nižšie oddelená.

Registrácia: `INFO = BookmakerInfo(key="fortuna", bookmaker="FortunaSK", family="Fortuna", site="https://www.ifortuna.sk", replaces=("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk"))` (`__init__.py:6-10`). Zapojením `BOOKMAKERS=fortuna` sa staršie zdroje tej istej identity vypnú (`registry.replaced`, `main.py:79`).

## Čo adaptér zbiera

- **PREMATCH: bez filtrov všetky doložené vetvy ponuky.** Dynamicky sa objavujú zápasy, outrighty a dostihy; `FORTUNA_SPORTS`/`FORTUNA_TOURNAMENTS` rozsah vedia zúžiť (`adapter.sport_ids`). Detail zachová všetky trhy a výbery, ktoré parser prečíta. Trh bez doloženého vyhodnotenia, vrátane outrightov a dostihov, ide s `semantics=None` a `note`.
- **LIVE: voliteľne, predvolene vypnuté.** `FORTUNA_LIVE=1` zapne natívny `FortunaLive` (STOMP + REST snímky/dorovnanie). Bez neho `Coverage.gaps` uvádza `FORTUNA_LIVE=0: LIVE zápasy sa nezbierajú`. Odmietnutie spojenia je terminálne; historický 403 ani dnešný konfiguračný strop nie sú výsledkom merania kapacity.
- **Browser zber (tretej cesty) nezapisuje adaptér, ale hub.** Rozšírenie v bežnom Chrome posiela natívne REST/WS capture do dashboardu na 8768; `HubSource` z toho skladá tie isté dávky kontraktu (`hub_source.py:1-16`). Scanner ich číta cez `INGEST_REMOTE=fortuna=http://127.0.0.1:8768` (`config.py:49`).
- **Arbitráž je užšia než zber.** Virtuálne/e-varianty klasických športov môžu ostať `sport_unmapped`, aby sa nespárovali s reálnymi zápasmi (`mapping.py`). Surové športy a neklasifikované trhy ostávajú v kontrakte. Skóre sa posiela len pre futbal, kde je jeho tvar overený (`SCORE_SPORTS`).

## Objavovanie zápasov a trhov

Reťazec (natívny engine `surebet/fortuna/prematch.py`):

1. **Športy** – `GET /structure/api/v1_0/sports` (`sports_ttl` 300 s). Pri kladnom `fixturesCount` sa pre `MATCHES` alebo `OUTRIGHTS` načíta `sport/{sid}/tournaments`; pre `RACES` samostatne `sport/{sid}/races` (oboje `tournaments_ttl` 180 s). Odpoveď dostihov obsahuje aj súťaže.
2. **Ponuka turnaja** – `GET /structure/api/v1_0/tournament/{tid}/matches` a/alebo `…/outrights` podľa jeho `features` (`matches_ttl` 900 s, obnovuje sa aj pri zmene `fixturesCount`). Vetvy vlastnia svoje ID samostatne: úspech alebo zlyhanie jednej nemaže položky druhej. Pri kombinácii sa deklarovaný `fixturesCount` porovnáva so zjednotením oboch; rozdiel vidno v `count_mismatches` a `reasons`.
3. **Typ udalosti** – PREMATCH outright alebo dostih ostáva oprávnený na obnovu, kým je v príslušnom autoritatívnom zozname, aj po uvedenom čase začiatku. Pre bežné zápasy ostáva doterajšie pravidlo časového prechodu. Neznáme aktívne vetvy sa hlásia ako medzera, nie ako prázdna ponuka.
4. **Trhy** majú dva kanály s vlastným časom snímky (`prematch.py:41-50`):
   - **detail** `GET /markets/api/v1_0/fixture/{fid}/markets` – platná snímka nahradí všetky trhy zápasu; pri 404 dočasný prehľad, pri neplatnom tele ostáva posledná snímka bez nového potvrdenia,
   - **prehľad** `GET /markets/api/v1_0/fixtures/markets/overview?fixtureIds=…` – hlavné trhy viacerých zápasov jednou požiadavkou (`FORTUNA_OVERVIEW_BATCH`); ako hlavný kanál autoritatívny pre trhy, ktoré pozná,
   - **typovaný vedľajší prehľad** `…/overview?fixtureIds=…&marketTypeIds=…` – popri detailoch dávky až 50 zápasov (`FORTUNA_SIDE_BATCH`, overené 10/20/50 vracajú to isté ako jednotlivé volania) len typy z codebooku `GET /offer/markets/api/v1_0/codebook/sport/{sportId}/overview-market-types?timeFilter=all` (TTL `FORTUNA_CODEBOOK_TTL` 6 h; futbal 13 typov, hokej 12, tenis 8). Únia typov športov dávky je zoradená, strop `FORTUNA_SIDE_TYPE_CAP` 64; zápas bez úspešného codebooku kanál nemá. Zlúčenie je aditívne – nahradí len vrátené trhy (typovaný prehľad má na zápas strop ~3 línie na typ a celkový strop trhov podľa počtu žiadaných typov – 12 typov → 18 trhov, 13 → 19 –, absencia nič nedokazuje) a neobnovuje `markets_at`/`detail_at` zápasu; obnovené trhy nesú vlastný `received_at` a `max_age` z intervalu prehľadu ich pásma. Trh z posledného detailu (`FixtureView.detail_ids`) však nevyprší skôr, než by vypršal podľa detailu (`adapter._map_prematch`), lebo ďalšia dávka ho môže pre strop vynechať; trh, ktorý detail nepotvrdil, má len platnosť prehľadu – žiadny limit sa nepredlžuje.

Koniec zoznamu sa spozná podľa úspešnej autoritatívnej odpovede: odstránenie zápasu/trhu je dovolené len po úspešnej odpovedi, zlyhaná požiadavka nikdy nemaže dáta ani neposúva časy, a stará odpoveď (menší `Result.started_at`) nikdy neprepíše novšiu množinu trhov (`prematch.py:22-27`). Nový/zrušený zápas je vidieť zmenou `fixturesCount`, 404 na `matches` alebo `removed` v `status()`.
Ak novší nadradený zoznam znova potvrdí chýbajúce položky v jedinej vetve `MATCHES`,
po 404 alebo neúplnej odpovedi sa na opravu nečaká celé `matches_ttl`. Pri neúplnej
odpovedi s kratším zoznamom než deklarujú obe strany sa nový pokus plánuje najskôr
60 s od posledného. Kladný súčet zmiešanej vetvy nehovorí, že turnaj má aj zápasy.
Neúplný zoznam (explicitná ďalšia strana, poškodený alebo duplicitný riadok, nesúlad počtu vo
výlučnej vetve zápasov) pridá známe platné položky, no neodstraňuje chýbajúce. Stav pokrytia
zostáva neúplný. Počet deklarovaný inou vetvou nie je dôkazom neúplnosti.
Športové stránky `sport/{sid}/matches` sú bez kurzov. Súbežný prechod 32 neprázdnych
športov našiel aj opačný rozdiel: platný budúci zápas bol v súťažnom zozname, ale
nie na športovej stránke. Používame ich iba na nezávislé porovnanie; úplnosť a
autorita na odstránenie sa nepreukázali. Metóda a počty sú vo `VERIFICATION.md`.

Prvé detaily zisťujú klasifikáciu podľa tých istých pravidiel, aké používa export; vek kurzu,
párovanie ani zisk ju nemenia. Z prehľadu sa dá doložiť podporovaný trh, nie neprítomnosť ďalších trhov.
Podporované zápasy pravidelne dostávajú úplný detail; rozhoduje splatnosť, horizont a potvrdenie
trhov, ktoré prehľad neobnovil. Ostatné sa obnovujú vo voľnej kapacite po 30 minútach; po 45 minútach
súťažia termínom s detailmi, ktoré prehľad nepotvrdil. Nie je to SLA. Podporovaný šport bez podporovaného
trhu môže doplniť voľné miesto v dávke. Plán sa prispôsobuje bežiacej kapacite; `max_age` je nezávislý.

Štruktúrne úlohy (`_structure_tasks`, `_take_tasks`) sa delia na **objavovanie** – prvé načítanie, chyba, zmena `fixturesCount` turnaja, vynútené znovunačítanie po štarte zápasu – ktoré má vždy prednosť, a **obyčajnú obnovu podľa TTL**. Kým sú splatné trhy, obnova počká do `STRUCTURE_DEFER` (1,5) × TTL; potom ide pred trhy, ale rozložená žetónmi (`STRUCTURE_SLACK` 1,5 × dopyt štruktúry, najviac `STRUCTURE_BURST` 2 naraz), od najstaršej splatnosti. Keď trhy nič nepotrebujú, obnova beží bez stropu. Úplnosť objavovania (`status()['coverage']['discovery_complete']`) toleruje zoznam do `STRUCTURE_GRACE` (2) × TTL; novšie zlyhanie zoznamu je neúplnosť ako doteraz (`_list_state`).

Pri obyčajnom zápase PREMATCH je po uplynutí plánovaného štartu zastavená aj ručná obnova
kurzov; overí sa nadradený zoznam, údaje o stave a čase sa naďalej objavujú cez katalóg.
Neskorší potvrdený čas vráti zápas do frontu na nový detail. Hodiny samy nikdy nemenia typ na LIVE.

LIVE objavovanie (`fortuna/live.py`): `GET /structure/api/v1_0/live/sports?timeFilter=live` → `…/live/sport/{sid}/tournaments?categories=true&timeFilter=live` → `…/live/tournament/{tid}/matches?timeFilter=live` (404 = turnaj bez LIVE zápasu, `live.py:1290-1345`).
LIVE plánovač strieda splatné snímky s katalógovými GET pod rovnakým stropom; katalógový prechod nemá
výhradný prístup k HTTP. Neúplný katalóg nesmie odstrániť známe ID a výsledok prechodu neprepíše
dostupnosť z novšej WS správy. Po reconnecte môže snímku aplikovať iba požiadavka rezervovaná
v novej relácii. Meranie pôvodných medzier a rozsah offline dôkazu: `VERIFICATION.md`, audit 19. 11.

## Transport a protokoly

- **REST API host:** `FORTUNA_API_BASE`, predvolene `https://api.ifortuna.sk/offer` (`config.py:84`). Klient `FortunaHTTP` dedí zdieľaný `PoliteHTTP` (`api.py:1-15`, `ingestion/transport/http.py`): jeden `requests.Session` s keep-alive poolom na pruh, najviac `max_in_flight` (=`FORTUNA_WORKERS`, LIVE `FORTUNA_LIVE_SNAPSHOT_WORKERS`) súbežných požiadaviek a centrálny odstup štartov cez `providers.RateLimiter` (PRE-MATCH a LIVE majú vlastný pruh). Hlavičky sú len `Accept: application/json` a `Accept-Language: sk-SK`; žiadne cookies, tokeny ani falošné hlavičky. Predvolené PRE-MATCH `min_interval` = `FORTUNA_MIN_INTERVAL` 0,25 s a `FORTUNA_WORKERS=2`, LIVE `FORTUNA_LIVE_MIN_INTERVAL` 0,5 s (`config.py:72`, `:75`, `:88`); existujúca `.env` má prednosť pred novými predvolenými hodnotami.
- **Reakcie servera (`http.py:1-20`, `:110-160`):**
  - **401/403** → zastaví VŠETKY požiadavky na `block_pause` (predvolene 900 s) a označí dôvod (`pause_reason`),
  - **429/503** → rešpektuje `Retry-After` (sekundy aj HTTP dátum), inak exponenciálny backoff s jitterom; pauza sa kontroluje aj po čakaní v limiteri,
  - **5xx/timeouty** → adaptívne zdvojnásobenie odstupu (najviac `max_interval` 8 s), po sérii úspechov postupný návrat k `min_interval` – nikdy nie pod nakonfigurovaný limit,
  - opakované 5xx/timeout: krátka pauza, jednotlivá požiadavka sa hneď neopakuje; strop dekódovaného tela `max_bytes` (16 MB) → `too_large`.
- **SockJS/STOMP 1.2 (LIVE):** WS základ `FORTUNA_WS_BASE` = `wss://ws-offer.ifortuna.sk/stomp` (`config.py:85`), URL session `{ws_base}/{server}/{token}/websocket` (`live.py:1413`). Kodek je zdieľaný `ingestion/transport/stomp.py` (SockJS `o`/`h`/`a[…]`/`c[…]`, escapovanie hlavičiek, `content-length` v bajtoch, heartbeat `[\"\\n\"]`). Topiky: `GLOBAL_TOPICS = (/topic/offer/sk/fixtures, /topic/offer/v2/sk/miniscoreboard)` a `PREFIX_MARKET = /topic/offer/sk/market.` (`live.py:42-44`). Pred handshakeom sa robí nekritický SockJS `info` GET (`_info_url`, `adapter.py:56-59`): timeout/5xx sa započíta do `info_failed` a pokračuje sa; HTTP 401/403/429 alebo odmietnutý WS (`ws_http_*`) je **terminálny** – runtime sa zastaví a vyžaduje reštart (`live.py:1030-1075`).
- **Chrome rozšírenie (browser zber, žurnál protokolu 2):** karty objavujú zápasy, samostatná zberová karta drží vlastný SockJS/STOMP socket a plánovane sťahuje REST detaily; všetko ide cez CDP capture do `FeedHub`. Hub spracúva len správy od rozšírenia (nič sa nedopytuje Fortuny), `seq` je súvislý pre `(client_instance, run_id, tab_id, generation)`, ACK potvrdzuje najdlhší súvislý prefix a diera kontinuitu zneplatní; kontrola aj ingest používajú POST na loopback s párovacím tokenom a presným `chrome-extension://ID` pôvodom (`hub.py:1-22`, `fortuna_feed/README.md`).

## Úvodný stav a priebežné aktualizácie

**PREMATCH (REST, dva kanály).** Platný detail je úplná náhrada. Netypovaný prehľad je autoritatívny pre svoje hlavné trhy; typovaný bočný prehľad je aditívny. Pri oneskorenom detaile vyhrajú iba trhy prehľadu vyžiadané po začiatku detailu. Platnosť je `FORTUNA_MAX_AGE_FACTOR` (2) × základný interval kanála, bez boostu. Detail uchováva mierku a násobok volatility z času potvrdenia (`FixtureView.detail_scale`, `detail_adapt`); prehľad používa rolu požiadavky daného trhu (`Market.overview_request`). Čas potvrdenia je čas jeho odpovede (`Market.received_at`).

**LIVE (WS náhrada + REST snímka).** Poradie je SUBSCRIBE `market.{fid}` → buffer → REST snímka `fixture/{fid}/markets` → zlúčenie (`live.py:8-16`). Fortuna nemá poradové číslo trhu, preto: trh je identifikovaný `market.id`, `MARKET UPDATE` = celá nová verzia trhu, `DELETE` = tombstone; pri zlúčení so snímkou vyhráva WS verzia, ak prišla v okne `[t_req − margin, t_resp + margin]`; ak sa obsah od snímky líši, trh je **AMBIGUOUS** a do `views()` sa nepustí, kým nepríde ďalšia WS správa alebo dorovnanie (`FORTUNA_LIVE_RECONCILE_SEC` 90 s) (`live.py:9-14`, `:460-520`). DELETE na topicu prehľadu sa ignoruje. Zápas je použiteľný len ak session beží, je synchronizovaný v TEJTO session, `kind == LIVE`, status `ACTIVE`, `hasMarkets is not False`, nie je zmazaný a spojenie nie je vypršané (`live.py:700-712`).

**Výpadok, duplicita, správy mimo poradia, nové spojenie.**
- Ticho na WS dlhšie ako `FORTUNA_LIVE_STALE_SEC` (25 s, `config.py:94`) = STALE; kurz sa nepoužije, kým nepríde správa alebo snímka (`live.py:780-790`).
- Reconnect má exponenciálny backoff 1→60 s s jitterom; session dlhšia ako `healthy_sec` (60 s) backoff resetuje. Po výpadku sa lokálne odbery zrušia, všetko sa resubskribuje (`wanted_topics`) a každý zápas potrebuje novú kvalifikovanú snímku tejto session (`live.py:1015-1075`).
- Duplicitná snímka sa preskočí (`snapshot_started` → `snapshot_due` rozbehnutú snímku neplánuje znova); `inflight_timeout` uvoľní rezerváciu mŕtveho vlákna (`live.py:558-580`).
- PREMATCH: kolo zberu, ktoré spadne, zber nezastaví – `ERROR_PAUSE_SEC` 5 s a pokračuje sa; pauza HTTP klienta (401/403/429) dá `PAUSED_PAUSE_SEC` 30 s (`adapter.py:47-49`, `:91-112`).

**Čo robí zdroj nepoužiteľným (`Health.usable=False` s dôvodom; most potom nič neexportuje, `bridge._chosen`, `bridge.py:157-170`):**
- PREMATCH: zber nebol spustený / je zastavený / vlákno skončilo → `stopped`; HTTP klient je v pauze → `paused` (`adapter._prematch_health`, `adapter.py:169-190`).
- LIVE: WS má `terminal_reason` (napr. `ws_http_403`) → `blocked` s dôvodom aj poslednou chybou – kontroluje sa **pred** „runtime nebeží“, lebo terminálne zastavenie runtime ukončí; runtime nebeží bez terminálneho dôvodu → `stopped`; WS stav ≠ `CONNECTED` (vrátane `STALE`) → `error` (`adapter._live_health`).
- Zdroj bez dávky dlhšie ako `Health.ttl` (PREMATCH/LIVE `HEALTH_TTL` = 30 s, `adapter.py:46`) je v store stale; hub zdroj má `ttl = hub.stale_after` = 25 s (`hub_source.py:59-69`). Strata kontinuity (`epoch`/`after`) = zdroj nepoužiteľný až do ďalšej snímky (`contract.py:1-16`, `runtime.Runner.pump`).

**Ako to vidí kontrakt:** vek kurzu nesie `confirmed_at` + `max_age` (`Fixture.confirmed_at`/`max_age`, voliteľne vlastné na trhu). `Quote.expires` je minimum z `confirmed_at + max_age` a lehoty použiteľnosti samotného zdroja (`bridge._event`); kurz preto neprežije zamlčaný zdroj ani vo vyrovnávacej pamäti scannera. Čas potvrdenia PREMATCH = `markets_at` poslednej aplikovanej odpovede (trhy z detailu majú vlastný `received_at`); LIVE = čas posledného prijatého rámca, takže nezmenený zápas cestuje ako **heartbeat `confirmed`** (posunie len `confirmed_at` bez zmeny obsahu).

## Diagnóza reálneho behu (17. 11. 2026)

Vstup: `ingest_status.json` používateľovho behu v procese (`BOOKMAKERS=fortuna`, `FORTUNA_LIVE=1`, ~17 min po štarte) a inšpektor na 127.0.0.1:8790 (lokálne HTTP, žiadna požiadavka na Fortunu). Inšpektor hlásil PREMATCH 790/2 045 zápasov, 22/28 športov, 153/373 súťaží, 13 410 starých trhov, 154 expirovaných zápasov, 1 255 čakajúcich; LIVE 0 zápasov, runtime nepoužiteľný.

**LIVE – potvrdené odmietnutie, príčina neznáma:** pôvodný `websocket.create_connection(url, timeout=10)` dostal pri HTTP upgrade `WebSocketBadStatusException: HTTP 403`, `terminal_reason = "ws_http_403"`. REST objavovanie LIVE fungovalo (178 zápasov, 84 turnajov, `complete`), `tracked 178 / synced 0`, `unusable no_session 178`. Historický záznam neobsahuje hlavičky ani telo odmietnutia; nedokazuje konkrétne pravidlo Origin, Cloudflare, autentifikácie ani závislosť od prehliadača. Runtime sa správne zastavil bez opakovania. `_live_health` teraz kontroluje terminálny dôvod pred `running`, takže zdroj je `blocked` s dôvodom `ws_http_403`, nie iba „LIVE runtime nebeží“.

**LIVE – legitímna alternatíva:** browser zber (`surebet/fortuna_feed` rozšírenie 0.3.3 + `surebet.fortuna_validation` na 8768, `hub_source.py`). Zberová karta v bežnom Chrome používateľa drží vlastný SockJS/STOMP socket a REST detaily s explicitným súhlasom a štartom používateľa; 403/challenge/odmietnutý WS sú terminálne. Reálny beh 15. 11. 2026 (`docs/fortuna-spustenie.md` §13): ~8,2 úspešných detailov/s, 0× 403/429, LIVE REST vek 88/90 s. Export ide cez `/odds/v1` (zdroje `browser-live`, `browser-prematch`), takže ho scanner aj inšpektor čítajú bez úprav (`INGEST_REMOTE=fortuna=http://127.0.0.1:8768`).

**PREMATCH – potvrdené príčiny:**
1. **Kapacita vs. dopyt.** `FORTUNA_MIN_INTERVAL` 0,5 s = 2 req/s; plánovač hlásil `demand_rps 3.233`, `overloaded true`, `est_full_detail_pass_sec 994`. Prvý prechod ~2 000 zápasov pri 2 req/s nutne trvá ~17–20 min; inšpektor bol odčítaný počas neho (`never_fetched 868` = „čaká na stiahnutie“, nie strata). Zápas bez prvej snímky sa do kontraktu neposiela, takže „zozbierané < známe“ je pravdivé.
2. **Obnova štruktúry vyhladovala trhy.** `_take_tasks` dával všetkým splatným štruktúrnym úlohám absolútnu prednosť a `matches_ttl` 900 s bez rozptylu spôsobil, že ~360 zoznamov zápasov bolo splatných naraz: posledné okno 60 s = 119 požiadaviek, z toho 118 `matches`; kolo 8 = 153 štruktúrnych z 242. Medzitým už stiahnuté zápasy presiahli 2 × interval → expirované zápasy a staré trhy. Opravené rozdelením objavovania a obnovy (vyššie).
3. **Účtovanie.** `totalMarketCount` je v záznamoch aj v reálnom behu príznak 0/1, nie počet (deklarované „trhy“ 1 996 = počet zápasov); adaptér, hub aj `mapping.py` z neho robili `declared["markets"]`/`declared_markets` – odstránené, surová hodnota ostáva v `Fixture.extra["total_market_count"]`. Deklarované športy/súťaže boli z katalógu vrátane čisto LIVE ponuky (188 zápasov `other_kind`), ktorú PREMATCH kanál nezbiera – menovateľ je teraz počet rôznych športov/turnajov známych PREMATCH zápasov. Čakajúce zápasy sú nezačaté bez prvej snímky (`coverage.eligible − covered`).
4. **„Zmeny za minútu“.** Odmerané na bežiacom inšpektore: Fortuna 191 záznamov/120 s = 95,5/min, z toho `event_new` 184, `event_start` 4, `event_removed` 3, žiadny pohyb kurzu. ~11 913/min Fortune nepatrí – globálny feed (~26–33 tis./min) tvorí takmer celý TIPOS LIVE. Tracker emituje len skutočné rozdiely; zmena `confirmed_at`/`max_age` nevytvára záznam.

**Následné meranie 18. 11.:** autorizovaná R9 rampa 2/4/6/8 req/s prešla bez chyby (249 GET vrátane objavovania, všetky HTTP 200). Predvolený PREMATCH odstup je preto 0,25 s a 2 workery: polovica rýchlosti aj súbežnosti posledného čistého kroku. Nie je to záruka kapacity inej IP ani plošnej čerstvosti; presné merania sú v `VERIFICATION.md`. Started PREMATCH zápas zostane v pohľadoch do znovunačítania zoznamu a expiruje poctivo.

## Natívny handshake bez prehliadača (17. 11. 2026)

`surebet/fortuna/live.py:_default_ws_factory` otvára spojenie s `suppress_origin=True` a pravdivým `User-Agent: surebet-scanner (native Python collector)`. Neposiela falošný webový Origin, identitu Chrome, cookies ani prihlasovacie údaje. Rovnakú factory používa kapacitná sonda `probe.r10`; SockJS/STOMP, odbery, synchronizácia, mapovanie a kontrakt zostávajú nezmenené.

Pri neúspešnom HTTP upgrade je v `status()["ws"]["handshake_failure"]` iba stav, povolené hlavičky `server`, `cf-ray`, `cf-mitigated`, `content-type` (krátke tlačiteľné ASCII hodnoty) a počet bajtov tela, nie telo ani text výnimky. `Set-Cookie`, autorizácia, presmerovania a ostatné hlavičky sa nezverejňujú. HTTP 401/403/429 alebo explicitné `CF-Mitigated: challenge` pri `info`/handshake sú terminálne; zber nevyskúša iné identity ani transport.

**Natívny LIVE overený proti reálnej Fortune so súhlasom používateľa.** `stomp/info` vrátil HTTP 200; spojenie bez Origin a s pravdivým UA prijalo STOMP `CONNECTED`, odbery a skutočné aktualizácie aj odstránenia trhov. Po úvodnom päťminútovom overení prešiel aj celý 19,5-minútový beh CLI + Odds Inspector: PREMATCH detaily 2 125/2 125 objavených oprávnených zápasov, LIVE 120/127 v koncovom pohľade, oba zdroje použiteľné, bez prehliadača a prihlasovacej session. Nie je to dôkaz outrightov, bezstratového WS ani 100 % živého katalógu. Presné počty, vek dát a medzery sú v `VERIFICATION.md`.

Úspech potvrdzuje použiteľnosť nového handshake, nie izolovanú príčinu starého HTTP 403: zmenili sa naraz Origin aj UA a historické odmietnutie nemá podrobné hlavičky. Starý handshake sa znova neskúšal; nie je dôkaz konkrétneho pravidla Origin, WAF ani autentifikácie. Reálny krátky beh nie je záruka neobmedzenej kapacity, úplnej ponuky alebo dlhodobej kontinuity. PREMATCH R9 bola následne povolená samostatne; LIVE REST limit zostáva 0,5 s.

Overený príkaz (už existujúce zapojenie adaptéra, predvolene export na 127.0.0.1:8770):

```bash
BOOKMAKERS=fortuna FORTUNA_LIVE=1 python -m surebet.ingestion serve
```


## Prečo táto stratégia

- **PREMATCH len cez REST.** Web na stránke PREMATCH zápasu `market.{id}` neodoberá; vlastný odber PREMATCH zápasu nedostal za 21 min ani jednu správu, hoci sa kurzy v REST zmenili – PREMATCH preto ide len cez REST (`surebet/fortuna/README.md`, „Overené na reálnom webe“).
- **Detail ako plná náhrada.** V dostupných PREMATCH záznamoch nie je doložený hromadný endpoint úplných detailov. Prehľad potvrdzuje len vrátené trhy; podmienené odpovede štruktúry nie sú potvrdením cien.
- **LIVE konzervatívne kvôli chýbajúcemu poradovému číslu trhu.** Bez čísla sa nedá zistiť, či je snímka novšia než posledná WS správa; preto okno `±margin` a AMBIGUOUS blokovanie namiesto hádania.
- **Tri zdroje tej istej stávkovky.** Natívny PREMATCH engine, natívny LIVE runtime a browser zber (rozšírenie) sa dopĺňajú: natívny PREMATCH zbiera detaily, natívny LIVE spracúva push, a browser zber je nezávislá cesta pri odmietnutí natívneho WS (presný pôvod historického HTTP 403 nie je dokázaný). Most (`bridge._chosen`) vyberie **jeden stav na zápas podľa id**: ak ho nesie viac použiteľných zdrojov, vyhrá LIVE a potom novšie `confirmed_at`; ostatné sa spočítajú ako `shadowed`. Dva trhy jedného zápasu, ktoré by dali rovnaký kľúč, sa vyradia oba (`duplicate_key`) – radšej nič než nesprávny kurz.

## Znovupoužité spoločné komponenty

Zdieľané (`surebet/ingestion/`):

| Vrstva | Súbor | V Fortune použité na |
|---|---|---|
| Kontrakt `surebet-odds/1` | `contract.py` | `Batch`/`Fixture`/`Market`/`Selection`/`Semantics`/`Health`/`Coverage` |
| Skladanie rozdielu | `adapter.BatchBuilder`, `Same`, `Item` | snapshot/delta, heartbeat `confirmed`, `removed` (`adapter.py:104-133`) |
| Kontinuita a stav | `store.OddsStore` | posledný stav na zdroj, tombstones, odmietnuté dávky/trhy |
| Význam → kľúč | `semantics.engine_market` | jediné miesto vzniku kľúča scannera (`semantics.py:56-82`) |
| Most | `bridge.export`/`one`/`explain` | `Event`/`Quote`, dôvody vyradenia s počtom |
| Pokrytie | `coverage.measure` | vyzbierané vs. známe, vek potvrdení, `problems` |
| Beh a provider | `runtime.Runner`, `IngestProvider` | adaptér vo vláknach, `fetch() -> list[Event]` |
| Prenos medzi procesmi | `wire.respond`, `wire.RemoteAdapter` | `GET /odds/v1/sources`/`changes` |
| Register | `registry` | `fortuna` = balík s `INFO` a `adapter.build()` |
| Transportné kocky | `transport/http.PoliteHTTP`, `transport/stomp` | slušný HTTP klient a SockJS/STOMP kodek |

Špecifické pre Fortunu (zámerne nezdieľané): `fortuna/prematch.py` (objavovanie a plánovač nad verejnou štruktúrou Fortuny), `fortuna/live.py` `LiveSync` (REST snímka vs. WS náhrada celého trhu s oknom ±margin – iná synchronizačná schéma než verziované patche), `fortuna/parse.py`/`model.py` (natívny JSON → model), `mapping.py` (natívne ID → kontrakt), `hub_source.py` (hub → kontrakt) a `fortuna_id`-ový kód rozšírenia. Architektúra to zdôvodňuje: `LiveSync` a `VersionedStream` sú dve rôzne schémy, spoločná abstrakcia by bola domnienka bez druhého používateľa (`docs/ingestion-architecture.md` §1).

## Mapovanie na kontrakt

- **Identita.** Kontraktné ID sú natívne ID Fortuny: zápas `ufo:mtch:…`, trh `ufo:mkt:…`, výsledok `ufo:opt:…`, typ trhu `ufo:mtyp:…`, šport `ufo:sprt:…`, turnaj `ufo:tour:…` (overené vo fixtures, napr. `fixtures/detail_1xn-022.json`). `Quote.trace` = `zdroj|trh|výsledok` pre ladenie (`bridge.py`).
- **Šport.** `sport_raw` = natívne ID alebo SEO; `sport` = názov scannera z `mapping.SPORTS` (None = `sport_unmapped`), mapuje sa podľa ID, nie podľa `type` (Kriket má `baseball`, eHokej `unknown`).

| Natívne ID Fortuny | Šport scannera |
|---|---|
| `ufo:sprt:00` | soccer |
| `ufo:sprt:0x` | tennis |
| `ufo:sprt:0i` | basketball |
| `ufo:sprt:0j` | tabletennis |
| `ufo:sprt:0w` | icehockey |
| `ufo:sprt:0m` | volleyball |
| `ufo:sprt:0y` | handball |
| `ufo:sprt:02` / `03` / `04` | esports |

- **Čas, účastníci, stav.** `start` = `start_ms/1000`, `home`/`away` z účastníkov v poradí stávkovky, `competition` = názov turnaja alebo `tournament_seo`, `url` = odkaz zápasu; `extra` nesie `category_id`, `kind`, `status`, `has_markets`, `sportradar_ids`. Natívny stav ≠ `ACTIVE`, `hasMarkets=false` alebo LIVE zápas/trh v PREMATCH kanáli → kontraktný `status=SUSPENDED` a `extra.closed_reason` (`status_<x>` / `has_markets_false` / `kind_live`), takže most zápas odmietne ako `fixture_suspended` (`mapping._closed_reason`, `mapping.fixture`).
- `participant_ids` uchováva natívne ID podľa explicitnej roly `HOME`/`AWAY`, nie poradia v poli. V 64 rôznych zápasoch uložených zoznamov mali obe roly ID; `ufo:mtch:1xo-01h` uvádza Liberec (AWAY) pred Třincom (HOME). Číslo ani rovnosť s číslom inej stávkovky nie sú globálny identifikátor. Chýbajúci doklad neznižuje rozsah zberu a nemá vplyv na významy trhov.
- **Kotva párovania (WP2.A).** `Fixture.refs` = `{"sportradar": <prvé ID>}` zo `sportradar_ids` (dôkaz: `tests.py::recorded()`, 72/80 zápasov nesie práve jedno ID). Spoločný menný priestor s Tipos `sportradar` je overený živým zberom 23. 11. 2026 (`docs/matching-learning-validation.md` §2: 201/201 zhôd ID mali rovnaký šport aj začiatok, 0 obrátených či konfliktných orientácií). Kotva aj tak prejde `_hard_veto` (šport, čas, mená, trieda); neistá orientácia nikdy nespojí kurzy. Synottip zostáva neoverený.
- **Vek kurzu.** `Fixture.confirmed_at`/`max_age` (+ voliteľné na trhu) → `Quote.expires`; arbitráž expirovaný kurz nepoužije ani v cache (`docs/ingestion-architecture.md` §5).

**Klasifikované trhy.** Typ trhu dostane `Semantics` len pri presnej zhode pravidla, sady výsledkov a kontrolných polí (`specifiers is None`, `variant in (None, "STANDARD")`, zhoda `synthetic_group_key`); inak ostane bez významu s dôvodom (`classify`, `mapping.py:110-124`).

| Pravidlo (podľa typu trhu, hokej `ufo:sprt:0w`) | Semantics | Kľúč scannera | Dôkaz o vyhodnotení |
|---|---|---|---|
| `ufo:mtyp:0w-00` | winner/3/match/regulation | `h2h_regtime` | „Výsledok zápasu – riadny čas, 1/0/2“, group `match`; overené na HAR (live#896, live#1371, 59 PRE-MATCH prehľadov) |
| `ufo:mtyp:0w-0d` | winner/2/match/overtime | `h2h` | „Víťaz zápasu do rozhodnutia – vrátane predĺženia a nájazdov“, group `winner(incl._ot_and_decisive_so)`; HAR |
| `ufo:mtyp:0w-01` | double_chance/3/match/regulation | `dc` | „Výsledok zápasu - dvojtip – riadny čas“, role `10/02/12`; HAR |
| `ufo:mtyp:0w-0f` | totals/2/match/overtime/unit=goals | `totals_<line>` | „Počet gólov do rozhodnutia – vrátane predĺženia a rozhodujúceho nájazdu“, čiara z `params.line`; HAR |
| `ufo:mtyp:0w-05` | totals/2/match/regulation/unit=goals | `rt_totals_<line>` | „Počet gólov v zápase“, group `total_goals`; **prenesené z produkcie** (`surebet/providers/fortuna.py:213`), vyhodnotenie neoverené |
| `ufo:mtyp:0w-0j` | winner/3/period<k>/regulation | `p<k>_h2h` | „Výsledok <k>. tretiny“, group `1st_period`/`2nd_period`/`3rd_period`; záznamy detail_1xn-022/0bo |
| `ufo:mtyp:0w-0o` | btts/2/period<k>/regulation | `p<k>_btts` | „Každý z tímov dá gól v <k>. tretine“, group `<n>th_period_-_both_teams_to_score`; záznamy |
| `ufo:mtyp:0w-0b` | btts/2/match/regulation | `rt_btts` | „Každý z tímov dá gól v zápase“, group `both_teams_to_score` **bez** prípony `(incl._ot_and_decisive_so)` = riadny čas (§ 14.11 herného plánu: „v zápase“ = základný hrací čas); výsledky presne `Áno`/`Nie`; detail_1xn-022 (`ufo:mkt:1xn-022-034`, Áno 1,08 / Nie 7,00); `test_mapping_hockey_match_btts` |
| `ufo:mtyp:0w-0l` | totals/2/period<k>/regulation/goals | `p<k>_totals_<line>` | „Počet gólov v <k>. tretine“, group `<n>th_period_-_total_goals`; záznamy |
| `ufo:mtyp:0w-0m` / `0w-0n` | totals/2/period<k>/regulation/side | `home_p<k>_totals_<line>` / `away_p<k>_totals_<line>` | „<tím> počet gólov v <k>. tretine“ – názov typu + group; záznamy |
| `ufo:mtyp:0w-0r` | handicap/2/period<k>/regulation/goals | `p<k>_ah_<line>` | „Handicap v <k>. tretine“, group `<n>th_period_-_handicap`, výsledky 1/2 (±x); záznamy |
| `ufo:mtyp:0w-06` / `0w-08` | totals/2/match/regulation/side | `home_rt_totals_<line>` / `away_rt_totals_<line>` | „<tím> počet gólov v zápase“ – názov typu; záznamy (detail_1xn-022/0bo) |
| `ufo:mtyp:0w-0g` / `0w-0h` | totals/2/match/overtime/side | `home_totals_<line>` / `away_totals_<line>` | „<tím> počet gólov do rozhodnutia“ – group `(incl._ot_and_decisive_so)`; ceny sa na rovnakých čiarach líšia od riadneho času |
| `ufo:mtyp:0w-04` | handicap/2/match/regulation/goals | `rt_ah_<line>` | „Handicap v zápase“, group `match:_handicap` (bez prípony incl.) = riadny čas; záznamy |
| `ufo:mtyp:0w-0e` | handicap/2/match/overtime/goals | `ah_<line>` | „Handicap do rozhodnutia“, group `handicap(incl._ot_and_decisive_so)`; záznamy |
| `ufo:mtyp:0w-02` | draw_no_bet/2/match/regulation | `dnb` | „Výsledok zápasu bez remízy“ bez „do rozhodnutia“, group `draw_no_bet`; ceny iné ako 0w-0d (detail_1xn-022 3,75/1,28 vs. 3,30/1,34); herný plán § 15.2 a § 14.11 (základný hrací čas) |
| `ufo:mtyp:0w-03` | margin/1/match/regulation/goals | `rt_margin` | „Víťazný náskok v zápase“, výsledky „0“ / „1 o 2“ / „2 o 3 a viac“ → intervaly rozdielu `0:0`, `2:2`, `:-3`; § 15.2 |
| `ufo:mtyp:0w-0t` | double_chance/3/period<k>/regulation | `p<k>_dc` | „Výsledok <k>. tretiny - dvojtip“, group `<n>th_period_-_double_chance`, výsledky 10/02/12 |
| `ufo:mtyp:0w-0q` | draw_no_bet/2/period<k>/regulation | `p<k>_dnb` | „Výsledok <k>. tretiny bez remízy“, group `<n>th_period_-_draw_no_bet`, výsledky 1/2 |
| `ufo:mtyp:0w-0c` | combo/6 (winner 1X2 + totals, obidva riadny čas) | `x:h2h_regtime&rt_totals_<line>` | „Výsledok zápasu a počet gólov v zápase“, výsledky „1\|X\|2 / +\|- <čiara>“ (X = remíza), group `match_result/total_goals`; čiaru siberieme z výsledkov; „v zápase“ = riadny čas (§ 14.11, § 15.2); cenová konzistencia marginalizovaných kurzov vs. 1X2 / počet gólov (max \|ΔP\| 0,0149/0,0148; detail_1xn-022/0bo 24. 11. 2026) |

| Pravidlo (podľa typu trhu, futbal `ufo:sprt:00`) – **prenesené z produkčného `surebet/providers/fortuna.py`, vyhodnotenie neoverené** | Semantics | Kľúč scannera |
|---|---|---|
| `00-2d` „Výsledok 1. polčasu“ (group `1st_half`) | winner/3/half1/regulation | `1h_h2h` |
| `00-03` „Výsledok zápasu bez remízy“ (`draw_no_bet`) | draw_no_bet/2/match/regulation | `dnb` |
| `00-01` „Výsledok zápasu - dvojtip“ (`match_-_double_chance`) | double_chance/3/match/regulation | `dc` |
| `00-0u` „Počet gólov“ (`total_goals_/_asian_total_goals`) | totals/2/match/regulation/goals | `totals_<line>` |
| `00-2i` „Počet gólov v 1. polčase“ | totals/2/half1/regulation/goals | `1h_totals_<line>` |
| `00-10` / `00-13` „<tím> počet gólov“ – názov typu musí presne sedieť s domácim/hosťom | totals/2/…/side=home/away | `home_totals_<line>` / `away_totals_<line>` |
| `00-1c` „Každý z tímov dá gól“ (Áno/Nie) | btts/2 | `btts` |
| `00-0b` „Handicap“ – výsledky „<tím> (±x)“ s presným menom tímu, zrkadlová čiara, `params.line` = čiara domácich | handicap/2/match/regulation/goals | `ah_<line>` |

| Pravidlo (podľa typu trhu, futbal `ufo:sprt:00`) – **doložené záznamami 23. 11. 2026** (detail_1xn-014/027) | Semantics | Kľúč scannera |
|---|---|---|
| `00-2w` „Výsledok 2. polčasu“ (group `2nd_half`) | winner/3/half2/regulation | `2h_h2h` |
| `00-3b` „Počet gólov v 2. polčase“ (group `2nd_half_total_goals/…`) | totals/2/half2/regulation/goals | `2h_totals_<line>` |
| `00-2h` „1. polčas: handicap“ (group `1st_half_handicap`) | handicap/2/half1/regulation/goals | `1h_ah_<line>` |
| `00-37` „2. polčas: handicap“ (group `2nd_half_handicap`) | handicap/2/half2/regulation/goals | `2h_ah_<line>` |
| `00-5z` „1. polčas: handicap H:A“ – európsky 3-cestný, čiara domácich = H−A (orientácia ako 00-61) | handicap/3/half1/regulation/goals | `1h_eh_<line>` |
| `00-60` „2. polčas: handicap H:A“ – európsky 3-cestný, čiara domácich = H−A | handicap/3/half2/regulation/goals | `2h_eh_<line>` |
| `00-61` „Handicap v zápase H:A“ – európsky 3-cestný (1/0/2), čiara domácich = H−A (orientácia „0:1“ = x2 cena) | handicap/3/match/regulation/goals | `eh_<line>` |
| `00-2j` / `00-2k` „1. polčas: <tím> počet gólov“ | totals/2/half1/regulation/side | `home_1h_totals_<line>` / `away_1h_totals_<line>` |
| `00-3c` / `00-3d` „2. polčas: <tím> počet gólov“ | totals/2/half2/regulation/side | `home_2h_totals_<line>` / `away_2h_totals_<line>` |
| `00-2n` „1. polčas: oba tímy dajú gól“ (group `both_teams_to_score_in_1st_half`) | btts/2/half1/regulation | `1h_btts` |
| `00-3g` „2. polčas: oba tímy dajú gól“ (group `both_teams_to_score_in_2nd_half`) | btts/2/half2/regulation | `2h_btts` |
| `00-24` „Multigóly“ (group `multigoals`) – výsledky „Bez gólu“, „1-3“, „7+“ = intervaly počtu gólov; prekryvy sú dovolené | range/1/match/regulation/goals | `range` |
| `00-29` / `00-2a` „1./2. poločas: multigóly“ | range/1/half1 / half2 | `1h_range` / `2h_range` |
| `00-25` / `00-27` „<tím> multigóly“, `00-16` / `00-17` „<tím> presne gólov“ – názov typu musí presne sedieť s domácim/hosťom | range/1/…/side=home/away | `home_range` / `away_range` |
| `00-3e` „2. polčas: presne gólov“ (0 / 1 / 2+) | range/1/half2 | `2h_range` |
| `00-09` „Víťazný náskok“ – „0“, „1.tím o 2“, „2.tím o 3+“ (1. tím = domáci podľa longName) | margin/1/match/regulation/goals | `margin` |
| `00-2f` / `00-2y` „Výsledok 1./2. polčasu - dvojtip“ | double_chance/3/half1 / half2 | `1h_dc` / `2h_dc` |
| `00-2g` / `00-2z` „1./2. polčas bez remízy“ | draw_no_bet/2/half1 / half2 | `1h_dnb` / `2h_dnb` |
| Pravidlo (podľa typu trhu, futbal `ufo:sprt:00`) – **kombinované trhy doložené záznamami 24. 11. 2026** (detail_1xn-014/027; mená častí v názve typu aj výsledkov, časti v riadnom čase; cenová konzistencia marginalizovaných kurzov vs. samostatné trhy toho istého zápasu; každé pravidlo nesie čísla v `evidence`) | Semantics | Kľúč scannera |
|---|---|---|
| `00-1l` „Výsledok zápasu a počet gólov v zápase <čiara>“ – výsledky „1\|0\|2 / +\|- <čiara>“ | combo/6 (winner 1X2 + totals) | `x:h2h&totals_<line>` |
| `00-20` „2. polčas: výsledok/počet gólov <čiara>“ – výsledky „1\|0\|2 / +\|-“, čiara z názvu trhu | combo/6 (winner 2. polčasu + totals 2. polčasu) | `x:2h_h2h&2h_totals_<line>` |
| `00-1j` „Zápas/oba tímy dajú gól“ – výsledky „1\|0\|2 / Áno\|Ano\|Nie“ | combo/6 (winner 1X2 + BTTS zápasu) | `x:h2h&btts` |
| `00-2q` „1. polčas: výsledok/oba tímy dajú gól“ – výsledky „1\|0\|2 / Áno\|Ano\|Nie“ | combo/6 (winner 1. polčasu + BTTS 1. polčasu) | `x:1h_h2h&1h_btts` |
| `00-1k` „Oba tímy dajú gól/počet gólov <čiara>“ – výsledky „Áno\|Nie / +\|- <čiara>“ | combo/4 (totals + BTTS; kanonicky totály pred BTTS, rola „over+yes“) | `x:totals_<line>&btts` |
| `00-26` „1. polčas/2. polčas Oba tímy dajú gól“ – výsledky „Áno\|Ano\|Nie / Áno\|Ano\|Nie“ | combo/4 (BTTS 1. polčasu + BTTS 2. polčasu) | `x:1h_btts&2h_btts` |
| `00-1n` „Výsledok 1. polčasu a výsledok zápasu“ – výsledky „<1. polčas>/<zápas>“ | combo/9 (winner 1. polčasu + winner zápasu) | `x:1h_h2h&h2h` |
| `00-2v` „Polčas/zápas a 1. polčas počet gólov 0.5“ – výsledky „<1. polčas>/<zápas> a +\|-0.5“ (ponuka smie vynechať nemožné kombinácie; úplný súčin 18 výsledkov, záznam má 12) | combo/18 (winner 1. polčasu + winner zápasu + totals 1. polčasu) | `x:1h_h2h&h2h&1h_totals_0.5` |


Intervalové trhy (`range`, `margin`) s rovnakým kľúčom most zlučuje; ten istý interval z dvoch trhov (napr. multigóly a presne gólov „0“) nesie vyšší kurz. Neznámy názov výsledku („Iný“) alebo duplicitný interval odmietne celý trh. Výpočet používa len plnú výhru intervalu (`arbitrage.leg_interval`), preto vrátenie vkladu pri DNB remíze nie je v zisku nikdy započítané.

Na všetkých záznamoch dávajú tieto pravidlá tie isté ceny ako produkčný provider aj referenčná cesta `normalize.py` (`tests.equivalence`, dve orákulá); navyše pridávajú len čiastočne ponúknuté trhy, a nové záznamové pravidlá pridávajú kľúče vymenované v `EXPECTED_EXTRA` (každý je dôkazom overeným tvarom z detailov). Volejbal (`ufo:sprt:0m`) má pravidlá podľa názvu typu z produkcie (`TYPE_NAME_RULES`: víťaz, víťaz 1. setu, počet bodov, počet setov, handicap setov) bez akéhokoľvek záznamu – neznámy tvar výsledkov ostane bez významu.

| Pravidlo (podľa presného názvu, overené 3. 11. 2026 na webe, nie v HAR) | Semantics | Kľúč scannera |
|---|---|---|
| `ufo:sprt:00` „Výsledok zápasu“ (1/0/2 aj 1/X/2) | winner/3/match/regulation | `h2h` |
| `ufo:sprt:0x` „Víťaz zápasu“ | winner/2/match/na | `h2h` |
| `ufo:sprt:0j` „Víťaz zápasu“ | winner/2/match/na | `h2h` |
| `ufo:sprt:0i` „Výsledok zápasu“ | winner/3/match/regulation | `h2h_regtime` |
| `ufo:sprt:0i` „Víťaz zápasu“ a „Víťaz zápasu (vrátane predĺženia)“ | winner/2/match/overtime | `h2h` |

Preťažený kľúč `h2h`: futbal = 1X2 po 90 min, hokej/basketbal = víťaz vrátane predĺženia (dvojcestný), tenis = víťaz zápasu; trojcestný výsledok v riadnom čase mimo futbalu je `h2h_regtime` (`semantics.py:1-12`).

**Známe, zámerne neklasifikované typy (`KNOWN_UNMAPPED`):** žiadne. `0w-02` (hokejová stávka bez remízy) je od 24. 11. 2026 klasifikovaná ako riadny čas.

Ostatné trhy (stovky ďalších typov) dostanú `note="typ trhu nie je overený"` a most ich vykáže ako `unclassified`; zbierajú a počítajú sa, len sa neporovnávajú.

## Konfigurácia, spustenie, testy

**Zapnutie (spoločné):** `.env` `BOOKMAKERS=fortuna` (`config.py:45`). Tým sa vypnú staršie zdroje tej istej identity (`registry.replaced`, `main.py:79`) a adaptér sa zavolá z `build_providers`/`build_live_providers` (`main.py:208`, `:239`).

**Kľúče `.env` (predvolené hodnoty z `config.py`):**

| Kľúč | Default | Význam |
|---|---|---|
| `BOOKMAKERS` | prázdne | `fortuna` zapne adaptér |
| `FORTUNA_SPORTS` / `FORTUNA_TOURNAMENTS` | prázdne | filtre (ID Fortuny alebo názov športu scannera); prázdne = všetko |
| `FORTUNA_MODE` | `balanced` | `light`\|`balanced`\|`max` |
| `FORTUNA_MARKETS` | `detail` | `detail` (fallback prehľad) \| `overview` |
| `FORTUNA_MIN_INTERVAL` | `0.25` | min. odstup štartov PRE-MATCH (s), R9 s 2× rezervou |
| `FORTUNA_INITIAL_RPS` | `1/FORTUNA_MIN_INTERVAL` | štart adaptívneho tempa; zadaním sa zapne adaptívny režim |
| `FORTUNA_ADAPTIVE_CEILING_RPS` | `FORTUNA_INITIAL_RPS` | počiatočné adaptívne pásmo; môže rásť po tvrdý strop |
| `FORTUNA_PREMATCH_MAX_RPS` | `10` | technický strop; nikdy neprebije nižší povolený limit |
| `FORTUNA_HARD_MAX_RPS` | nezadaný | tvrdý limit; pri Fortuna PREMATCH bez explicitnej hodnoty najviac 4/s, s nižším pôvodným limitom naďalej nižší |
| `FORTUNA_RATE_WINDOW_SEC` | `900` | hodnotiace okno 60–3600 s (min. 20 vzoriek) |
| `FORTUNA_RATE_STATE` | `native_rate.json` | stav tempa/backoffu podľa zdroja a pruhu (CWD služby) |
| `FORTUNA_WORKERS` | `2` | max. súbežných požiadaviek |
| `FORTUNA_OVERVIEW_BATCH` | `2` | max. dávka prehľadu |
| `FORTUNA_OVERVIEW_REFRESH` | `1` | dávkový prehľad popri detailoch |
| `FORTUNA_ADAPTIVE` | `0` | interval detailu podľa rýchlosti zmien |
| `FORTUNA_CYCLE_SEC` | `120` | okno plánovača |
| `FORTUNA_MAX_AGE_FACTOR` | `2` | `max_age` = faktor × interval kanála |
| `FORTUNA_API_BASE` | `https://api.ifortuna.sk/offer` | REST host |
| `FORTUNA_WS_BASE` | `wss://ws-offer.ifortuna.sk/stomp` | WS základ |
| `FORTUNA_LIVE` | `0` | zapne LIVE runtime |
| `FORTUNA_LIVE_MIN_INTERVAL` | `0.5` | min. odstup LIVE requestov |
| `FORTUNA_LIVE_INITIAL_RPS` / `_ADAPTIVE_CEILING_RPS` / `_HARD_MAX_RPS` / `_RATE_WINDOW_SEC` | ako PREMATCH | LIVE REST má vlastný pruh a vlastný envelope; push WS sa nepočíta ako polling |
| `FORTUNA_LIVE_SPORTS` | prázdne | filter zberu LIVE (scanner filtruje `LIVE_SPORTS`) |
| `FORTUNA_LIVE_RECONCILE_SEC` | `90` | REST dorovnanie zápasu |
| `FORTUNA_LIVE_DISCOVERY_SEC` | `120` | obnova zoznamu LIVE zápasov |
| `FORTUNA_LIVE_MAX_FIXTURES` | `500` | strop odberov `market.*` |
| `FORTUNA_LIVE_SNAPSHOT_WORKERS` | `2` | súbežné REST snímky LIVE |
| `FORTUNA_LIVE_STALE_SEC` | `25` | ticho na WS = STALE |
| `LIVE_SPORTS` | `soccer,esports` | športy, ktoré scanner v LIVE vôbec zobrazí |
| `INGEST_ONCE_SEC` | `900` | `--once`: čakanie na prvý úplný PREMATCH prechod |
| `INGEST_LIVE_ONCE_SEC` | `180` | `--live-once`: čakanie na prvý LIVE stav |
| `INGEST_VERIFY_AGE_SEC` | `120` | vek kurzu, pri ktorom sa pred odoslaním overí |
| `INGEST_VERIFY_MAX` | `5` | max. zápasov na overenie za sken |
| `INGEST_MAX_SEND_AGE_SEC` | `300` | starší kurz sa neodošle |
| `INGEST_REMOTE` | prázdne | `fortuna=http://127.0.0.1:8768` – čítaj zber z iného procesu |
| `INGEST_REMOTE_TOKEN` | prázdne | token pre vzdialený export (mimo localhost povinný) |
| `INGEST_SERVE` | `0` | scanner vystaví `/odds/v1` |
| `INGEST_HOST` / `INGEST_PORT` | `127.0.0.1` / `8770` | adresa exportu |

**Nominál a adaptívne tempo.** PREMATCH pruh štartuje na 4 požiadavkách/s (`FORTUNA_MIN_INTERVAL=0.25`), LIVE REST na 2/s (`FORTUNA_LIVE_MIN_INTERVAL=0.5`); pôvodný plánovač, `workers`, dávkovanie a čerstvosť sa nemenia. Bez `FORTUNA_*_HARD_MAX_RPS`/`_INITIAL_RPS`/`_ADAPTIVE_CEILING_RPS` je `current == initial == hard`, tempo sa nezvýši a platí pôvodné spomalenie/obnova v `PoliteHTTP` (každé zlyhanie zdvojnásobí odstup, po 20 úspechoch za sebou sa vráti o 0,8× k nominálu; 429/503 podľa Retry-After); adaptívny regulátor vtedy môže len spomaliť pri skoku p95 latencie. Explicitné hodnoty pod 0,05 rps sa odmietnu (technické minimum), takže `hard_max_rps=0` nezmení zdroj na neobmedzený. Explicitný envelope povolí rast len po dvoch zdravých tlakových oknách: ≥20 vzoriek, ≥98 % úspešnosť, ≥80 % využitie a ≥50 % vzoriek so skutočným tlakom na čerstvosť (`status().fixtures.overdue`); krok je najviac +15 % a +0,5 rps, strop `adaptive_ceiling_rps`/`hard_max_rps`; po zdravom vyťaženom okne sa tempo najprv vráti k `initial_rps`. Zníženie o 25 % nastane po 3 prechodných chybách za sebou, pri ≥5 % prechodných chýb v okne alebo skoku p95 nad `max(1,8× základňa, základňa + 150 ms)`; `Retry-After` má prednosť. Stav `current`, `ceiling`, `backoff`, základňa latencie a história úprav sa ukladajú do `FORTUNA_RATE_STATE` podľa zdroja a pruhu a prežijú reštart; metriky sú v `status().http.adaptive_rate` (LIVE pruh v `status().live.http.adaptive_rate`). 401/403/407 a explicitná HTTP výzva sú fail closed (terminálne aj bez STOP súboru), 429 zostáva terminálne len s nasadeným `SUREBET_NATIVE_STOP_FILE`; adaptívny stav nikdy nezruší STOP marker ani nezníži bezpečnostný strop.

**Tri režimy nasadenia:**

1. **V procese (`BOOKMAKERS=fortuna`):** adaptér beží vo vláknach scannera. `python -m surebet.main` (alebo `--once` / `--live-once`). `LIVE_SPORTS` obmedzuje len to, čo scanner počíta, nie zber (`runtime.providers(..., sports=config.LIVE_SPORTS)`, `main.py:239`).
2. **Browser zber + vzdialený export:** dashboard/receiver na 8768 s rozšírením (`./venv/bin/python -m surebet.fortuna_validation --port 8768 --storage /tmp/surebet-fortuna-validation`) vystaví `/odds/v1/*`, keď používateľ v paneli výslovne zapne export (`browser_source.export_gate`, `browser_source.py:500-505`). Scanner: `BOOKMAKERS=fortuna`, `INGEST_REMOTE=fortuna=http://127.0.0.1:8768`.
3. **Samostatný zberný proces:** `python -m surebet.ingestion serve` (číta `BOOKMAKERS` okrem kľúčov v `INGEST_REMOTE`; `INGEST_HOST`/`INGEST_PORT`/`INGEST_REMOTE_TOKEN`) a scanner s `INGEST_REMOTE`. Mimo localhost je token povinný (`wire.serve`).

**Odds Inspector (bez úprav dashboardu):** inšpektor číta `/odds/v1` každého zberu. V procese: `INGEST_SERVE=1` v scanneri alebo `python -m surebet.ingestion serve --port 8773`, potom `python -m surebet.inspector --only-export --export http://127.0.0.1:8773`. Browser zber: po zapnutí exportu v paneli 8768 `python -m surebet.inspector --only-export --export http://127.0.0.1:8768` (alebo bez `--only-export` s `.env` `BOOKMAKERS=fortuna`, `INGEST_REMOTE=fortuna=http://127.0.0.1:8768`). Oba exporty naraz (`--export … --export …`) ukážu natívny aj browser zdroj vedľa seba; most v scanneri vyberá jeden stav zápasu (LIVE vyhráva, potom novší `confirmed_at`). Natívny PREMATCH a browser zber súčasne zdvojnásobia záťaž Fortuny – pre LIVE stačí browser zber sám.

**Testy (offline, žiadna požiadavka na Fortunu):**

```bash
./venv/bin/python -m surebet.bookmakers.fortuna.tests    # mapping, hub_source/remote obsluha, pokrytie, freshness
./venv/bin/python -m surebet.fortuna.tests_prematch      # objavovanie, plánovač, dávky, čerstvosť
./venv/bin/python -m surebet.fortuna.tests_live          # LiveSync, snímky, session, STALE
./venv/bin/python -m surebet.tests                       # všetko vrátane Fortuny
./venv/bin/python -m surebet.fortuna.e2e                 # runtime proti lokálnemu HTTP+WS mocku
./venv/bin/python -m surebet.fortuna_feed.tests          # hub/receiver protokolu 2
```

## Ladenie

- **`ingest_status.json`** (zapisuje `runtime.write_status` každých `STATUS_EVERY_SEC` = 30 s, `runtime.py:26-27`): `bookmakers.<key>.{collect_errors, coverage[], export{PREMATCH,LIVE}, adapter}`. Pokrytie na zdroj nesie `collected`, `declared`, `pending`, `discovery_complete`, `classified_markets`, `confirmed_age{median,max}`, `problems`; export nesie počty zápasov/trhov/kurzov a dôvody vyradenia (`runtime.Runner.status`, `coverage.measure`).
- **`python -m surebet.ingestion status [--json]`** prečíta ten istý súbor, vypíše pokrytie a dôvody vyradenia a **skončí kódom 1**, ak niektorý zdroj hlási problém (`__main__._status`). Ak je súbor starší ako 4×30 s, hlási, že proces zberu nebeží.
- **`python -m surebet.ingestion explain fortuna <ufo:mtch:…>`** ukáže pri každom trhu kľúč alebo dôvod a všetky výbery s rolami – číta bežiaci export (`INGEST_REMOTE`/`INGEST_PORT`); `explain()` je v `bridge.py:224-242`.
- **`python -m surebet.ingestion list`** vypíše registrované adaptéry (pre Fortunu `fortuna FortunaSK rodina Fortuna PREMATCH+LIVE …`).
- **Typické dôvody vyradenia** (`bridge.py:1-16`) – poradie je zámerné, najprv identita a význam, až potom dostupnosť a čerstvosť. Zápas: `source_unusable`, `shadowed`, `sport_filtered`, `fixture_<stav>`, `sport_unmapped`, `no_participants`, `no_start`, `started` (PREMATCH po začiatku), `no_engine_markets`. Trh: `unclassified` (bez `Semantics`), `engine_unsupported`, `duplicate_key`, `market_<stav>`, `stale`, `clock_ahead`, `no_offered_selection`.
- **Web dashboard 8768** je diagnostika raw dát (všetky trhy vrátane nenormalizovaných a SUSPENDED); kontrola parsera je `BROWSER_REST`/`LOCAL_HAR` pár, nie nezávislé získanie (`fortuna_validation/README.md`).

## Známe obmedzenia

- **Vyhodnotenie väčšiny klasifikovaných trhov nie je doložené zo stránky.** Overené záznamami a referenčnou vetvou sú hokejové typy HAR, futbalové typy mimo 1X2 sú prenesené z produkčného providera (rovnaké ceny ako on, ale pravidlá vyhodnotenia Fortuny – 90 min, predĺženie, push – neboli overené). Nové typy z 23. 11. 2026 sú doložené názvom typu a `syntheticGroupKey`, vyhodnotenie (90 min, push) ale zostáva neoverené. Ak by produkčné pravidlo bolo chybné, adaptér chybu zdedí; preto sú v `COVERAGE.md` označené ako neoverené. Záznamy obsahujú tri športy (futbal, hokej + jeden nezmapovaný).
- **Bez ďalších dôkazov sa neklasifikujú nové typy** (presný výsledok, hráčske trhy, rohy, outrighty a dostihy); `KNOWN_UNMAPPED` a `note` uvádzajú dôvod.
- **Vzdialený/browser režim nemá `refresh`.** `RemoteAdapter` nevie požiadať zber o okamžité overenie zápasu, takže pre vzdialené kľúče platí len limit `INGEST_MAX_SEND_AGE_SEC` (predvolene 300 s); `INGEST_VERIFY_AGE_SEC`/`INGEST_VERIFY_MAX` sa uplatnia len pri adaptéri v procese (`docs/ingestion-architecture.md` §8, `main._verify_ingest`). Prednostné obnovenie (`boost`) posiela `RemoteAdapter` na pozadí cez `POST /odds/v1/boost`; spracuje ho len `python -m surebet.ingestion serve`, browser zber a receivery vrátia 404 bez vplyvu.
- **Prenos je celý zápas pri každej zmene.** Nový detail zápasu sa pošle celý: pri golden zápase so 1706 trhmi je snapshot dávky 1 455 614 B; ďalšia dávka bez zmien je prázdna delta približne 400–440 B (merané lokálne nad `tests_hub._golden_hub` + `Wire`). Pri LIVE zápasoch s tisíckami trhov je to viac práce než zmena jedného trhu; záťaž pri veľa súčasne sa meniacich veľkých zápasoch **nebola meraná** (`docs/ingestion-architecture.md` §8). Plánovaná evolúcia v2 je zmena na úrovni trhu.
- **PREMATCH aj LIVE trhy sú obmedzené stropmi:** `FORTUNA_LIVE_MAX_FIXTURES` (odbery nad strop nemajú kurzy), veľkosť dávky prehľadu (overené len 2 ID), `FORTUNA_WORKERS`/`FORTUNA_MIN_INTERVAL` pri neoťažení. Preťaženie plánovača sa hlási ako `schedule.overloaded`.
- **Natívny zber bol overený krátkymi reálnymi behmi, nie celodennou záťažou.** STOMP, LIVE detaily/aktualizácie a kontrakt do inšpektora sú overené; R9 vzorka mala 12 PREMATCH zápasov z troch športov. Plošné pokrytie, čerstvosť a limity závisia od ponuky/IP; maximum WS odberov 500 nebolo záťažovo overené. Aktuálne reálne merania sú v `VERIFICATION.md`; fixture tabuľky v `COVERAGE.md` zostávajú dôkazom iba pre záznamy.
- **Stav je len v pamäti.** Po reštarte sa čaká na prvý snapshot adaptéra; `ingest_status.json` je stav spred najviac 30 s a po smrti procesu zamrzne (starý súbor sa nedá odlíšiť od živého len podľa obsahu – `status` kontroluje jeho vek).
- **Kľúč `h2h` má v scanneri podľa športu rôzny význam** (futbal 1X2 po 90 min, hokej/basketbal víťaz vrátane predĺženia). Adaptér preto význam opisuje cez `Semantics` (`scope` regulation/overtime) a kľúč vzniká až v `ingestion/semantics.py`; zámena týchto dvoch trhov je pokrytá regresiou falošných arbitráží (`surebet/ingestion/tests.py`).

## Wave 1 (`feat/fortuna-v2-acquisition` nad `5b37790`)

- **Klasifikácia a športy:** rozšírené `TYPE_RULES` o futbal `00-00`, basketbal (`0i-*`, 18 typov), hádzanú (`0y-*`, 15 typov), tenis (`0x-*`, 11 typov + `0x-3t` v `KNOWN_UNMAPPED`), volejbal (`0m-*`, 10 typov), stolný tenis (`0j-*`, 6 typov) a e-športy (`02-00` cez `TEAM_NAMES`, `03-01`, `08-00` Overwatch, `23-01` Valorant). `Fixture.extra["esport_game"]` nesie kanonickú hru (`cs`, `lol`, `dota`, `ow`, `valorant`). Klasifikácia nemení `settlement.settlement_status()`.
- **Dynamický typovaný prehľad a `overview_age_sec`:** `PrematchEngine(..., overview_types_filter=mapping.useful_overview_types)` žiada iba klasifikované a výpočtom podporované typy z codebooku; `_fill_group` zoskupuje rovnaký šport. `status()["freshness"]["overview_age_sec"]` meria efektívny vek hlavných trhov (`max(overview_at, detail_at)`) iba pre oprávnené zápasy; surový vek je oddelený v `overview_raw_age_sec`.
- **Skoré vylúčenie SRL (`PrematchConfig.srl_exclusion=True`):** `model.is_srl_tournament` / `model.is_srl_fixture` vyraďujú SRL turnaje/zápasy už pri objavovaní bez narušenia `discovery_complete` (chránia skutočné e-športy, `S.r.l.` aj náhodné podreťazce). `mapping.fixture()` nastavuje hĺbkový príznak `extra["srl"] = True` (`bridge` → `srl_excluded`).
- **HTTP a výkon:** `FortunaHTTP` predvolene používa `redirects=False` (3xx = `blocked` + `ACCESS-STOP`). `ValuePool.value()` nahradil `json.dumps()` čistým Python kľúčom; `FixtureView` je kešovaný s príznakmi `has_overview`/`has_side_overview` a `_prematch_batch` používa `Same((view.fixture, view.markets), ...)`.
- **Wave 0 zdieľané kontrakty:**
  - `build()` konzumuje `bookmaker_config.load_bookmaker_config().get("fortuna")` (C7), podporuje `PrematchFreshnessPolicy` (`legacy` aj `unified_300s`, C2), `OverlapConsumer` (C3), fail-closed kontrolu ne-direct proxy (kým chýba `ingestion/proxy.py`).
  - `refresh(fixture_id, *, market_ids=None, deadline_ms=None, force_fresh=False)` podporuje C4 `RefreshResult` (vrátane `extract_market_confirmations`, single-flight deduplikácie a `force_fresh=True`) aj spätnú kompatibilitu 1-argumentového `bool` volania.
  - `capabilities() -> SourceCapabilities` (C5), `deep_link_capabilities() -> DeepLinkCapabilities` + `resolve_link()` (C13; Level 1 validované URL, Level 2/3 explicitne nepodporované), `review_evidence(limit=200)` (zoskupené dôkazy neznámych trhov).

## Produkčný PREMATCH: plán detailov pri `unified_300s` (6. 12. 2026)

`build()` odovzdáva rovnakú politiku čerstvosti adaptéru aj `PrematchConfig`. Pre klasifikovaný relevantný zápas je interval úplného detailu **kratší** z doterajšieho plánu (vrátane boostu) a cieľa politiky. Overená identita alebo čerstvý aktívny signál dáva cieľ podľa času do začiatku (v tejto konfigurácii 30/60/120/180 s); pre samotnú diagnostickú zhodu či chýbajúci signál platí 240 s. Je to termín plánovania, nie garancia služby ani nové povolenie na publikáciu. Rozhodujú zdrojové potvrdenie konkrétneho trhu, dostupnosť a pôvodné kontroly scannera.

Pri trvalo zaplnenom rade sa prvý detail radí podľa času objavenia, splatný typovaný prehľad a opakovaný detail podľa svojho termínu. Nové detaily a hromadné potvrdenia tak nespadnú za *každú* obnovu jedného známeho zápasu. Pri súbehu oboch termínov pre tú istú udalosť ju pokryje úplný detail; explicitná urgentná revalidácia zostáva prvá.

Neznámy zápas naďalej dostane úplný klasifikačný detail; nepodporované športy a trhy ostávajú v zbere na pozadí. Typovaný prehľad potvrdzuje len skutočne vrátené trhy. Nepredlžuje sa `max_age`, neprenáša sa čerstvosť na zvyšok detailu. `AdaptiveRate` ostáva jedinou bránou pre tempo: 20 req/s je povolené maximum, nie žiadané trvalé zaťaženie. Výsledky nasadenia a rollback: [VERIFICATION.md](VERIFICATION.md#produkčná-čerstvosť-prematch-6-12-2026).
