# Fortuna – integrácia

Adaptér: `surebet/bookmakers/fortuna/` · identita kurzov `FortunaSK` (rodina `Fortuna`) · web https://www.ifortuna.sk
Stav: overené na záznamoch a lokálnych mockoch; reálny beh v procese zo 17. 11. 2026 diagnostikovaný z jeho `ingest_status.json` a inšpektora (bez nových požiadaviek na Fortunu) · opravy po tomto behu voči reálnej stránke NEOVERENÉ · posledné overenie 17. 11. 2026

Registrácia: `INFO = BookmakerInfo(key="fortuna", bookmaker="FortunaSK", family="Fortuna", site="https://www.ifortuna.sk", replaces=("provider:fortuna", "ext:fortuna", "pulsescore:fortuna-sk"))` (`__init__.py:6-10`). Zapojením `BOOKMAKERS=fortuna` sa staršie zdroje tej istej identity vypnú (`registry.replaced`, `main.py:79`).

## Čo adaptér zbiera

- **PREMATCH: áno, predvolene všetko.** Bez filtrov sa objavujú všetky športy a turnaje dynamicky; `FORTUNA_SPORTS`/`FORTUNA_TOURNAMENTS` ich vedia zúžiť (`config.py:67-68`, `adapter.sport_ids` `adapter.py:41-53`). Pre každý PREMATCH zápas sa zbierajú všetky trhy a všetky výsledky, ktoré parser pozná – aj tie, ktorým scanner nerozumie; trh bez doloženého významu ide s `semantics=None` a `note` (`mapping.py:1-9`, `bridge.py:1-16`).
- **LIVE: voliteľne, predvolene vypnuté.** `FORTUNA_LIVE=1` (`config.py:87`) zapne `FortunaLive` (WS + REST snímky, `adapter.py:16-18`, `:288-307`). Bez neho je LIVE zdroj v `Coverage.gaps` ako `FORTUNA_LIVE=0: LIVE zápasy sa nezbierajú` (`adapter.py:225`). **Reálny beh 17. 11. 2026: handshake WS z Pythonu dostal HTTP 403, runtime sa správne zastavil a LIVE z tejto cesty nezbiera nič** (pozri „Diagnóza reálneho behu“). Funkčná LIVE cesta je browser zber (režim 2 nižšie).
- **Browser zber (tretej cesty) nezapisuje adaptér, ale hub.** Rozšírenie v bežnom Chrome posiela natívne REST/WS capture do dashboardu na 8768; `HubSource` z toho skladá tie isté dávky kontraktu (`hub_source.py:1-16`). Scanner ich číta cez `INGEST_REMOTE=fortuna=http://127.0.0.1:8768` (`config.py:49`).
- **Vedome sa nezbiera:** virtuálne/e-varianty klasických športov (zámerne ostávajú `sport_unmapped`, aby sa nespárovali s reálnymi zápasmi, `mapping.py:21-24`); trhy mimo doložených pravidiel dostanú význam až po overení (pozri tabuľku nižšie a `KNOWN_UNMAPPED`); skóre sa posiela len pre futbal, kde je jeho tvar overený (`SCORE_SPORTS`, `mapping.py:28`).

## Objavovanie zápasov a trhov

Reťazec (natívny engine `surebet/fortuna/prematch.py`):

1. **Športy** – `GET /structure/api/v1_0/sports` (`prematch.py:35`, TTL `sports_ttl` 300 s). Berú sa len športy s `MATCHES` a `fixturesCount > 0`; ostatné sú `non_match` a nefetchujú sa (`prematch.py:110`, `:1165`).
2. **Turnaje športu** – `GET /structure/api/v1_0/sport/{sid}/tournaments` (TTL `tournaments_ttl` 180 s). Turnaj s `MATCHES` a `fixturesCount > 0` sa plánuje, ostatné sú `non_match` (`prematch.py:36`, `:1206`).
3. **Zápasy turnaja** – `GET /structure/api/v1_0/tournament/{tid}/matches` (TTL `matches_ttl` 900 s, obnova pri zmene `fixturesCount`). Deklarované `fixturesCount` sa porovnáva s prijatými zápasmi – rozdiel je viditeľný v `status()['tournaments']['count_mismatches']` a v `reasons` (nikdy nie ticho).
4. **Trhy** majú dva kanály s vlastným časom snímky (`prematch.py:41-50`):
   - **detail** `GET /markets/api/v1_0/fixture/{fid}/markets` – autoritatívna plná náhrada všetkých trhov zápasu; pri 404/neplatnej odpovedi automatický fallback na prehľad,
   - **prehľad** `GET /markets/api/v1_0/fixtures/markets/overview?fixtureIds=…` – hlavné trhy viacerých zápasov jednou požiadavkou (`FORTUNA_OVERVIEW_BATCH`). Popri detailoch beží len od dávky 5 (`OVERVIEW_SIDE_MIN_BATCH`, `prematch.py:66`).

Koniec zoznamu sa spozná podľa úspešnej autoritatívnej odpovede: odstránenie zápasu/trhu je dovolené len po úspešnej odpovedi, zlyhaná požiadavka nikdy nemaže dáta ani neposúva časy, a stará odpoveď (menší `Result.started_at`) nikdy neprepíše novšiu množinu trhov (`prematch.py:22-27`). Nový/zrušený zápas je vidieť zmenou `fixturesCount`, 404 na `matches` alebo `removed` v `status()`.

Plánovač (`run_cycle`) drží jednu frontu úloh nad poolom `FORTUNA_WORKERS` vlákien bez bariéry dávky, dedupňuje rozpracovaný šport/turnaj/zápas a poradie určuje normalizovaným meškaním `(now − snímka)/interval − 1`; intervaly sú podľa času do štartu (`PrematchConfig.tiers` = ≤1 h 120 s, ≤6 h 300 s, ≤24 h 900 s, inak 3600 s; `prematch.py:82`, `:226-235`).

Štruktúrne úlohy (`_structure_tasks`, `_take_tasks`) sa delia na **objavovanie** – prvé načítanie, chyba, zmena `fixturesCount` turnaja, vynútené znovunačítanie po štarte zápasu – ktoré má vždy prednosť, a **obyčajnú obnovu podľa TTL**. Kým sú splatné trhy, obnova počká do `STRUCTURE_DEFER` (1,5) × TTL; potom ide pred trhy, ale rozložená žetónmi (`STRUCTURE_SLACK` 1,5 × dopyt štruktúry, najviac `STRUCTURE_BURST` 2 naraz), od najstaršej splatnosti. Keď trhy nič nepotrebujú, obnova beží bez stropu. Úplnosť objavovania (`status()['coverage']['discovery_complete']`) toleruje zoznam do `STRUCTURE_GRACE` (2) × TTL; novšie zlyhanie zoznamu je neúplnosť ako doteraz (`_list_state`).

LIVE objavovanie (`fortuna/live.py`): `GET /structure/api/v1_0/live/sports?timeFilter=live` → `…/live/sport/{sid}/tournaments?categories=true&timeFilter=live` → `…/live/tournament/{tid}/matches?timeFilter=live` (404 = turnaj bez LIVE zápasu, `live.py:1290-1345`).

## Transport a protokoly

- **REST API host:** `FORTUNA_API_BASE`, predvolene `https://api.ifortuna.sk/offer` (`config.py:84`). Klient `FortunaHTTP` dedí zdieľaný `PoliteHTTP` (`api.py:1-15`, `ingestion/transport/http.py`): jeden `requests.Session` s keep-alive poolom na pruh, najviac `max_in_flight` (=`FORTUNA_WORKERS`, LIVE `FORTUNA_LIVE_SNAPSHOT_WORKERS`) súbežných požiadaviek a centrálny odstup štartov cez `providers.RateLimiter` (PRE-MATCH a LIVE majú vlastný pruh). Hlavičky sú len `Accept: application/json` a `Accept-Language: sk-SK`; žiadne cookies, tokeny ani falošné hlavičky. PRE-MATCH `min_interval` = `FORTUNA_MIN_INTERVAL` 0,5 s, LIVE `FORTUNA_LIVE_MIN_INTERVAL` 0,5 s (`config.py:72`, `:88`).
- **Reakcie servera (`http.py:1-20`, `:110-160`):**
  - **401/403** → zastaví VŠETKY požiadavky na `block_pause` (predvolene 900 s) a označí dôvod (`pause_reason`); nič sa neobchádza,
  - **429/503** → rešpektuje `Retry-After` (sekundy aj HTTP dátum), inak exponenciálny backoff s jitterom; pauza sa kontroluje aj po čakaní v limiteri,
  - **5xx/timeouty** → adaptívne zdvojnásobenie odstupu (najviac `max_interval` 8 s), po sérii úspechov postupný návrat k `min_interval` – nikdy nie pod nakonfigurovaný limit,
  - opakované 5xx/timeout: krátka pauza, jednotlivá požiadavka sa hneď neopakuje; strop dekódovaného tela `max_bytes` (16 MB) → `too_large`.
- **SockJS/STOMP 1.2 (LIVE):** WS základ `FORTUNA_WS_BASE` = `wss://ws-offer.ifortuna.sk/stomp` (`config.py:85`), URL session `{ws_base}/{server}/{token}/websocket` (`live.py:1413`). Kodek je zdieľaný `ingestion/transport/stomp.py` (SockJS `o`/`h`/`a[…]`/`c[…]`, escapovanie hlavičiek, `content-length` v bajtoch, heartbeat `[\"\\n\"]`). Topiky: `GLOBAL_TOPICS = (/topic/offer/sk/fixtures, /topic/offer/v2/sk/miniscoreboard)` a `PREFIX_MARKET = /topic/offer/sk/market.` (`live.py:42-44`). Pred handshakeom sa robí nekritický SockJS `info` GET (`_info_url`, `adapter.py:56-59`): timeout/5xx sa započíta do `info_failed` a pokračuje sa; HTTP 401/403/429 alebo odmietnutý WS (`ws_http_*`) je **terminálny** – runtime sa zastaví a vyžaduje reštart (`live.py:1030-1075`).
- **Chrome rozšírenie (browser zber, žurnál protokolu 2):** karty objavujú zápasy, samostatná zberová karta drží vlastný SockJS/STOMP socket a plánovane sťahuje REST detaily; všetko ide cez CDP capture do `FeedHub`. Hub spracúva len správy od rozšírenia (nič sa nedopytuje Fortuny), `seq` je súvislý pre `(client_instance, run_id, tab_id, generation)`, ACK potvrdzuje najdlhší súvislý prefix a diera kontinuitu zneplatní; kontrola aj ingest používajú POST na loopback s párovacím tokenom a presným `chrome-extension://ID` pôvodom (`hub.py:1-22`, `fortuna_feed/README.md`).

## Úvodný stav a priebežné aktualizácie

**PREMATCH (REST, dva kanály).** Detail je autoritatívna **plná náhrada** trhov zápasu; prehľad je autoritatívny pre trhy, ktoré pozná (hlavné trhy a jednočiarové typy – zmena čiary = nové ID, chýbajúci trh hneď zmizne), ostatné trhy z detailu ostanú so svojím časom a vypadnú vekom; starší detail neprepíše novší prehľad (`fortuna/README.md`, `prematch.py:41-50`). Kurz pre scanner platí najviac `FORTUNA_MAX_AGE_FACTOR` (2) × očakávaný interval kanála, z ktorého trh pochádza, bez skrátenia boostom (`adapter._max_age`, `adapter.py:192-195`); čas kurzu je čas odpovede, ktorá ho priniesla (`Market.received_at`).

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

**Ako to vidí kontrakt:** vek kurzu nesie `confirmed_at` + `max_age` (`Fixture.confirmed_at`/`max_age`, voliteľne vlastné na trhu) a exportovaný kurz `Quote.expires = confirmed_at + max_age`. Čas potvrdenia PREMATCH = `markets_at` poslednej aplikovanej odpovede (trhy z detailu majú vlastný `received_at`); LIVE = čas posledného prijatého rámca, takže nezmenený zápas cestuje ako **heartbeat `confirmed`** (posunie len `confirmed_at` bez zmeny obsahu) (`adapter.py:12-18`, `adapter.py:270-285`, `adapter.py:600-620`).

## Diagnóza reálneho behu (17. 11. 2026)

Vstup: `ingest_status.json` používateľovho behu v procese (`BOOKMAKERS=fortuna`, `FORTUNA_LIVE=1`, ~17 min po štarte) a inšpektor na 127.0.0.1:8790 (lokálne HTTP, žiadna požiadavka na Fortunu). Inšpektor hlásil PREMATCH 790/2 045 zápasov, 22/28 športov, 153/373 súťaží, 13 410 starých trhov, 154 expirovaných zápasov, 1 255 čakajúcich; LIVE 0 zápasov, runtime nepoužiteľný.

**LIVE – potvrdená príčina:** `live.py` otvára WS cez `websocket.create_connection(url, timeout=10)` na `wss://ws-offer.ifortuna.sk/stomp/<server>/<session>/websocket`; status behu: `last_error = "WebSocketBadStatusException: HTTP 403"`, `terminal_reason = "ws_http_403"`, REST objavovanie LIVE fungovalo (178 zápasov, 84 turnajov, `complete`), `tracked 178 / synced 0`, `unusable no_session 178`. Server odmietol handshake HTTP 403 (dokumentácia browser zberu ho pripisuje Cloudflare; presné pravidlo sa offline dokázať nedá). Runtime sa podľa pravidiel zastaví bez opakovaní – to je správne a **neobchádza sa** (žiadne „prehliadačové“ hlavičky, cookies ani opakovanie). Chyba adaptéra: `_live_health` kontroloval `running` pred `terminal_reason`, takže inšpektor ukazoval len „LIVE runtime nebeží“ a 403 skryl – opravené, zdroj je `blocked` s dôvodom `ws_http_403`.

**LIVE – legitímna alternatíva:** browser zber (`surebet/fortuna_feed` rozšírenie 0.3.3 + `surebet.fortuna_validation` na 8768, `hub_source.py`). Zberová karta v bežnom Chrome používateľa drží vlastný SockJS/STOMP socket a REST detaily s explicitným súhlasom a štartom používateľa; 403/challenge/odmietnutý WS sú terminálne. Reálny beh 15. 11. 2026 (`docs/fortuna-spustenie.md` §13): ~8,2 úspešných detailov/s, 0× 403/429, LIVE REST vek 88/90 s. Export ide cez `/odds/v1` (zdroje `browser-live`, `browser-prematch`), takže ho scanner aj inšpektor čítajú bez úprav (`INGEST_REMOTE=fortuna=http://127.0.0.1:8768`).

**PREMATCH – potvrdené príčiny:**
1. **Kapacita vs. dopyt.** `FORTUNA_MIN_INTERVAL` 0,5 s = 2 req/s; plánovač hlásil `demand_rps 3.233`, `overloaded true`, `est_full_detail_pass_sec 994`. Prvý prechod ~2 000 zápasov pri 2 req/s nutne trvá ~17–20 min; inšpektor bol odčítaný počas neho (`never_fetched 868` = „čaká na stiahnutie“, nie strata). Zápas bez prvej snímky sa do kontraktu neposiela, takže „zozbierané < známe“ je pravdivé.
2. **Obnova štruktúry vyhladovala trhy.** `_take_tasks` dával všetkým splatným štruktúrnym úlohám absolútnu prednosť a `matches_ttl` 900 s bez rozptylu spôsobil, že ~360 zoznamov zápasov bolo splatných naraz: posledné okno 60 s = 119 požiadaviek, z toho 118 `matches`; kolo 8 = 153 štruktúrnych z 242. Medzitým už stiahnuté zápasy presiahli 2 × interval → expirované zápasy a staré trhy. Opravené rozdelením objavovania a obnovy (vyššie).
3. **Účtovanie.** `totalMarketCount` je v záznamoch aj v reálnom behu príznak 0/1, nie počet (deklarované „trhy“ 1 996 = počet zápasov); adaptér, hub aj `mapping.py` z neho robili `declared["markets"]`/`declared_markets` – odstránené, surová hodnota ostáva v `Fixture.extra["total_market_count"]`. Deklarované športy/súťaže boli z katalógu vrátane čisto LIVE ponuky (188 zápasov `other_kind`), ktorú PREMATCH kanál nezbiera – menovateľ je teraz počet rôznych športov/turnajov známych PREMATCH zápasov. Čakajúce zápasy sú nezačaté bez prvej snímky (`coverage.eligible − covered`).
4. **„Zmeny za minútu“.** Odmerané na bežiacom inšpektore: Fortuna 191 záznamov/120 s = 95,5/min, z toho `event_new` 184, `event_start` 4, `event_removed` 3, žiadny pohyb kurzu. ~11 913/min Fortune nepatrí – globálny feed (~26–33 tis./min) tvorí takmer celý TIPOS LIVE. Tracker emituje len skutočné rozdiely; zmena `confirmed_at`/`max_age` nevytvára záznam.

**Čo opravy nemenia:** 2 req/s zostáva (zvýšenie len po probe R9 so súhlasom, `docs/fortuna-runbook.md`); dopyt pri plnej ponuke je nad kapacitou, takže pri blízkych zápasoch zostane časť zápasov po 2 × interval expirovaná (pozri `VERIFICATION.md`, simulácia plánovača). Started PREMATCH zápas zostane v pohľadoch do znovunačítania zoznamu a expiruje poctivo.

## Prečo táto stratégia

- **PREMATCH len cez REST.** Web na stránke PREMATCH zápasu `market.{id}` neodoberá; vlastný odber PREMATCH zápasu nedostal za 21 min ani jednu správu, hoci sa kurzy v REST zmenili – PREMATCH preto ide len cez REST (`surebet/fortuna/README.md`, „Overené na reálnom webe“).
- **Detail ako plná náhrada.** Frontend nemá hromadný endpoint úplných detailov; jediná autoritatívna snímka všetkých trhov je `fixture/{id}/markets`. Prehľad je len doplnkový kanál hlavných trhov (a je autoritatívny pre jednočiarové typy).
- **LIVE konzervatívne kvôli chýbajúcemu poradovému číslu trhu.** Bez čísla sa nedá zistiť, či je snímka novšia než posledná WS správa; preto okno `±margin` a AMBIGUOUS blokovanie namiesto hádania.
- **Tri zdroje tej istej stávkovky.** Natívny PREMATCH engine, natívny LIVE runtime a browser zber (rozšírenie) sa dopĺňajú: natívny PREMATCH je presný pre všetky trhy, natívny LIVE dáva push zmien, a browser zber je nezávislá cesta, keď Python handshake na WS dostane 403 od Cloudflare. Most (`bridge._chosen`) vyberie **jeden stav na zápas podľa id**: ak ho nesie viac použiteľných zdrojov, vyhrá LIVE a potom novšie `confirmed_at`; ostatné sa spočítajú ako `shadowed` (`bridge.py:157-170`). Dva trhy jedného zápasu, ktoré by dali rovnaký kľúč, sa vyradia oba (`duplicate_key`) – radšej nič než nesprávny kurz (`bridge.py:9-14`).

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
- **Vek kurzu.** `Fixture.confirmed_at`/`max_age` (+ voliteľné na trhu) → `Quote.expires`; arbitráž expirovaný kurz nepoužije ani v cache (`docs/ingestion-architecture.md` §5).

**Klasifikované trhy.** Typ trhu dostane `Semantics` len pri presnej zhode pravidla, sady výsledkov a kontrolných polí (`specifiers is None`, `variant in (None, "STANDARD")`, zhoda `synthetic_group_key`); inak ostane bez významu s dôvodom (`classify`, `mapping.py:110-124`).

| Pravidlo (podľa typu trhu, hokej `ufo:sprt:0w`) | Semantics | Kľúč scannera | Dôkaz o vyhodnotení |
|---|---|---|---|
| `ufo:mtyp:0w-00` | winner/3/match/regulation | `h2h_regtime` | „Výsledok zápasu – riadny čas, 1/0/2“, group `match`; overené na HAR (live#896, live#1371, 59 PRE-MATCH prehľadov) |
| `ufo:mtyp:0w-0d` | winner/2/match/overtime | `h2h` | „Víťaz zápasu do rozhodnutia – vrátane predĺženia a nájazdov“, group `winner(incl._ot_and_decisive_so)`; HAR |
| `ufo:mtyp:0w-01` | double_chance/3/match/regulation | `dc` | „Výsledok zápasu - dvojtip – riadny čas“, role `10/02/12`; HAR |
| `ufo:mtyp:0w-0f` | totals/2/match/overtime/unit=goals | `totals_<line>` | „Počet gólov do rozhodnutia – vrátane predĺženia a rozhodujúceho nájazdu“, čiara z `params.line`; HAR |
| `ufo:mtyp:0w-05` | totals/2/match/regulation/unit=goals | `rt_totals_<line>` | „Počet gólov v zápase“, group `total_goals`; **prenesené z produkcie** (`surebet/providers/fortuna.py:213`), vyhodnotenie neoverené |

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

Na všetkých záznamoch dávajú tieto pravidlá tie isté ceny ako produkčný provider aj referenčná cesta `normalize.py` (`tests.equivalence`, dve orákulá); navyše pridávajú len čiastočne ponúknuté trhy. Volejbal (`ufo:sprt:0m`) má pravidlá podľa názvu typu z produkcie (`TYPE_NAME_RULES`: víťaz, víťaz 1. setu, počet bodov, počet setov, handicap setov) bez akéhokoľvek záznamu – neznámy tvar výsledkov ostane bez významu.

| Pravidlo (podľa presného názvu, overené 3. 11. 2026 na webe, nie v HAR) | Semantics | Kľúč scannera |
|---|---|---|
| `ufo:sprt:00` „Výsledok zápasu“ (1/0/2 aj 1/X/2) | winner/3/match/regulation | `h2h` |
| `ufo:sprt:0x` „Víťaz zápasu“ | winner/2/match/na | `h2h` |
| `ufo:sprt:0j` „Víťaz zápasu“ | winner/2/match/na | `h2h` |
| `ufo:sprt:0i` „Výsledok zápasu“ | winner/3/match/regulation | `h2h_regtime` |
| `ufo:sprt:0i` „Víťaz zápasu“ a „Víťaz zápasu (vrátane predĺženia)“ | winner/2/match/overtime | `h2h` |

Preťažený kľúč `h2h`: futbal = 1X2 po 90 min, hokej/basketbal = víťaz vrátane predĺženia (dvojcestný), tenis = víťaz zápasu; trojcestný výsledok v riadnom čase mimo futbalu je `h2h_regtime` (`semantics.py:1-12`).

**Známe, zámerne neklasifikované typy (`KNOWN_UNMAPPED`):**

| Typ | Dôvod |
|---|---|
| `ufo:mtyp:0w-04` | handicap v zápase – produkčné pravidlo (`surebet/providers/fortuna.py:230`) na reálnych dátach nikdy nezabralo (NBSP v názvoch výsledkov `1 (+0.5)`), bez prevádzkovej histórie, vyhodnotenie neoverené |
| `ufo:mtyp:0w-0e` | handicap do rozhodnutia – rovnaký dôvod |
| `ufo:mtyp:0w-02` | stávka bez remízy – neoverené, či platí len riadny čas |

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
| `FORTUNA_MIN_INTERVAL` | `0.5` | min. odstup štartov PRE-MATCH (s) |
| `FORTUNA_WORKERS` | `4` | max. súbežných požiadaviek |
| `FORTUNA_OVERVIEW_BATCH` | `2` | max. dávka prehľadu |
| `FORTUNA_OVERVIEW_REFRESH` | `1` | dávkový prehľad popri detailoch |
| `FORTUNA_ADAPTIVE` | `0` | interval detailu podľa rýchlosti zmien |
| `FORTUNA_CYCLE_SEC` | `120` | okno plánovača |
| `FORTUNA_MAX_AGE_FACTOR` | `2` | `max_age` = faktor × interval kanála |
| `FORTUNA_API_BASE` | `https://api.ifortuna.sk/offer` | REST host |
| `FORTUNA_WS_BASE` | `wss://ws-offer.ifortuna.sk/stomp` | WS základ |
| `FORTUNA_LIVE` | `0` | zapne LIVE runtime |
| `FORTUNA_LIVE_MIN_INTERVAL` | `0.5` | min. odstup LIVE requestov |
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

- **Vyhodnotenie väčšiny klasifikovaných trhov nie je doložené zo stránky.** Overené záznamami a referenčnou vetvou sú len 4 hokejové typy a názvové pravidlá; futbalové typy mimo 1X2, hokej `0w-05` a volejbal sú prenesené z produkčného providera (rovnaké ceny ako on, ale pravidlá vyhodnotenia Fortuny – 90 min, predĺženie, push – neboli overené). Ak by produkčné pravidlo bolo chybné, adaptér chybu zdedí; preto sú v `COVERAGE.md` označené ako neoverené. Záznamy obsahujú tri športy (futbal, hokej + jeden nezmapovaný).
- **Bez nového HAR nie je overený význam ďalších typov** (presný výsledok, hráčske trhy, rohy, 2. polčas…); `KNOWN_UNMAPPED` a `note` uvádzajú dôvod. Hokejové handicapy `0w-04`/`0w-0e` sa neporovnávajú (bez prevádzkovej histórie) a rozdiel `fixturesCount` (outrighty) zostáva neoverená hypotéza (`surebet/fortuna/README.md`, „Neoverené“).
- **Vzdialený/browser režim nemá `refresh`/`boost`.** `RemoteAdapter` nevie požiadať zber o okamžité overenie zápasu ani o prednostné obnovenie, takže pre vzdialené kľúče platí len limit `INGEST_MAX_SEND_AGE_SEC` (predvolene 300 s); `INGEST_VERIFY_AGE_SEC`/`INGEST_VERIFY_MAX` sa uplatnia len pri adaptéri v procese (`docs/ingestion-architecture.md` §8, `main._verify_ingest` `main.py:620-655`, `wire.RemoteAdapter` naposledy bez `refresh`).
- **Prenos je celý zápas pri každej zmene.** Nový detail zápasu sa pošle celý: pri golden zápase so 1706 trhmi je snapshot dávky 1 455 614 B; ďalšia dávka bez zmien je prázdna delta približne 400–440 B (merané lokálne nad `tests_hub._golden_hub` + `Wire`). Pri LIVE zápasoch s tisíckami trhov je to viac práce než zmena jedného trhu; záťaž pri veľa súčasne sa meniacich veľkých zápasoch **nebola meraná** (`docs/ingestion-architecture.md` §8). Plánovaná evolúcia v2 je zmena na úrovni trhu.
- **PREMATCH aj LIVE trhy sú obmedzené stropmi:** `FORTUNA_LIVE_MAX_FIXTURES` (odbery nad strop nemajú kurzy), veľkosť dávky prehľadu (overené len 2 ID), `FORTUNA_WORKERS`/`FORTUNA_MIN_INTERVAL` pri neoťažení. Preťaženie plánovača sa hlási ako `schedule.overloaded`.
- **Chovanie samotného adaptéra voči reálnej stránke nebolo po portáži znovu merané.** Všetky čísla a dôkazy v tomto dokumente pochádzajú zo záznamov vo `surebet/fortuna/fixtures`, lokálnych mockov a `surebet.ingestion evidence`, nie z čerstvého behu proti Fortune; reálne merania existujú len pre browser zber (`docs/fortuna-spustenie.md` §13). Maximálna čerstvosť a súbežnosť REST ani kapacita WS neboli znovu overené (probe R9/R10 sa spúšťa ručne, `surebet/fortuna/README.md`).
- **Stav je len v pamäti.** Po reštarte sa čaká na prvý snapshot adaptéra; `ingest_status.json` je stav spred najviac 30 s a po smrti procesu zamrzne (starý súbor sa nedá odlíšiť od živého len podľa obsahu – `status` kontroluje jeho vek).
- **Kľúč `h2h` má v scanneri podľa športu rôzny význam** (futbal 1X2 po 90 min, hokej/basketbal víťaz vrátane predĺženia). Adaptér preto význam opisuje cez `Semantics` (`scope` regulation/overtime) a kľúč vzniká až v `ingestion/semantics.py`; zámena týchto dvoch trhov je pokrytá regresiou falošných arbitráží (`surebet/ingestion/tests.py`).
