# Chance – integrácia

Adaptér: `surebet/bookmakers/chance/` · identita kurzov `ChanceSK` (rodina `Tipsport`) · web https://www.chance.sk
Stav: overené offline 26. 12. 2026 · zber vypnutý (`denied_403`)
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

Chance.sk je druhý kanál rovnakej platformy ako Tipsport: overené naživo 25. 12. 2026 – zhoda 1043/1043 ID
zápasov v zozname (tri rozdielne kurzy pri odstupe asi 15 s) a 923/923 buniek kurzu
v párovom detaile s odstupom 5 s (VERIFICATION.md). Adaptér preto zdieľa parsovanie a klasifikáciu
významu s balíkom `surebet.bookmakers.tipsport`, ale má vlastnú identitu `ChanceSK` (kanonické meno z
`surebet/source_budgets.json`; legacy PulseScore identita „Chance“ ostáva v `providers.LEGACY_FAMILIES`
pre staré dáta): produkčný Tipsport zdroj cudzie originy zámerne odmieta (`third_party_origin`
v `tipsport/cdp_source.py`). Engine rodinu deduplikuje (`arbitrage._top_families`, páry len z rôznych
rodín), takže ChanceSK a TipsportSK sa nikdy nespária proti sebe. Kurzy ChanceSK po prípadnej aktivácii
zostanú pod vlastnou identitou. Zhoda cien v každom okamihu nie je preukázaná.
Adaptér nahrádza starší PulseScore zdroj rovnakej identity (`replaces=("pulsescore:chance",)`
– politika `registry.replaced`, rovnaká ako bet365/doxxbet/fortuna).

**Publikum:** agenti/telemetria (stav zdroja, rozpočty, denied signály pre Inspector) a používatelia
Scannera cez overené kurzy (`/odds/v1` export brány). Nie je to priamy kanál na tipovanie.

## Čo adaptér zbiera

PREMATCH (INFO.live=False, LIVE sa touto cestou nezbiera). Zo zoznamu `POST /rest/offer/v2/offer` všetky
zápasy so všetkými bunkami `oppRows[].oppsTab[]` (hlavička + čiastočné ceny; capture 25. 12. 2026: 1043
zápasov, 22 športov, 1802 trhov, 4204 výberov po vyradení výplne s nulovými ID). Z detailu `GET /rest/offer/v3/matches/<id>` plnú
štruktúru trhov zápasu (capture: 446 trhov / 923 výberov). Trhy známe len zo zoznamu ostanú bez významu
(`semantics=None` + note) až do detailu – zbierajú sa, neporovnávajú. Príznak `inLive` sa ukladá do `extra`,
ale nie je dôkazom LIVE stavu (môže označovať budúci prenos). Objavovanie je automatické z plánu brány
(wanted/hot), nie z ručne otvorených kariet.

## Objavovanie zápasov a trhov

Reťazec: superšporty (`offerSuperSports[].id.superSportId`) -> záložky (`tabs[]` + `subTabs[]`) -> súťaže
(`offerCompetitionAnnuals[]`) -> zápasy (`matches[]`, ID `match.id`) -> trhy (detail: `eventTables[]` ->
`boxes[]` -> `cells[]`, trh = `eventId`; zoznam: bunky `oppsTab[]` grupované podľa `eventId`).
Stránkovanie zoznamu: `pagination.nextPage` (capture 25. 12. 2026: `nextPage=false`, celá ponuka v jednej
stránke pri limite 3000; kolektor musí `nextPage=true` dolistiť stránkou `page`). Koniec zoznamu = stránka
bez `nextPage`. V oboch cestách `ended` zápas uzavrie; `postponed`, `canceled`, `cancelled` a `abandoned`
ho pozastavia. Chýbajúci príznak pozastavenie neruší. Z plánu aj exportu také zápasy vypadnú.
SRL sa odfiltruje pred dávkou (`filtered_srl_events`); existujúci zápas odíde cez `removed`.
Zápasy viac než 6 h po štarte sa čistia pri `collect()`. Len úplný detail s dôkazom GROUP_ALL (`complete=True`) je autorita rozsahu;
neúplný detail nič nemaže (staré kurzy expirujú cez `max_age`).

Plán (`CaptureSource.plan`): `wanted` = nerozbehnuté zápasy, ktoré potrebujú detail – buď ho ešte žiadny
nemajú (prvé stiahnutie pre sémantiku/štruktúru; čerstvý prehľad cien ho nenahradí, inak by po
opakovanom overview wanted zostal trvalo prázdny), alebo ich najstaršie potvrdenie trhu exspiruje v
horizonte `_PLAN_LEAD_SEC` (obnova aj mimo top 60, v rámci rozpočtu kolektora). `hot` = prvých 60 podľa
štartu. Plánovanie časy kurzov nemení (MAX_AGE/confirmed_at ostávajú; regresný test
`test_plan_wants_first_detail_despite_fresh_overview`).

## Transport a protokoly

Browser-dependent výnimka (rovnaká ako produkčný Tipsport): anonymná karta `https://www.chance.sk/kurzy`
v Chrome automatu (`tools/bet365-cdp`), požiadavky `fetch()` v kontexte stránky s `credentials:'include'`
(serverová relácia JSESSIONID z /kurzy; bez nej API vracia 401/403). REST endpointy zdieľané s Tipsportom:
zoznam `POST /rest/offer/v2/offer?limit=3000`, detail `GET /rest/offer/v3/matches/<id>?fromResults=false`.
v3 pohľady `POST /rest/offer/v3/offer` zatiaľ nie sú zachytené vo fixtures – cesta ich neprijíma (fail closed).
Karta je v `BUDGET_SITES` (izolovaný BrowserContext + zákaz skriptov stránky; `ownTabRaw` to z neho odvodzuje).
Pred prvým REST dopytom sa čaká na potvrdený dokument na vlastnom origine, dokončené načítanie,
kontrolu výzvy a platnú anonymnú reláciu. Bez potvrdenia sa zber zastaví. Pri troch chybách sa
60-sekundová pauza kontroluje po najviac 500 ms kvôli vypnutiu a neúplnému účtovníctvu.
Limity a STOP: tempo riadi zdieľaný AdaptiveRate s stropmi výhradne z centrálnej konfigurácie
(`effective_ceiling_rps` AJ `technical_max_rps` musia byť kladné; žiadny legacy `chance_rps`, žiadny
predvolený 1/3/s ani technický fallback 10 – bez platného rozpočtu kolektor nevykoná požiadavku a
`main.mjs` kartu ani neotvorí). Pri 401/403/407/429/redirect/challenge – vrátane HTTP 200 s HTML telom
(Cloudflare) – kolektor zber zastaví (najmenej 30 min, Retry-After aj nad 30 min) a hlási bráne
`/__surebet_blocked`; trvalý zákaz vlastní brána. Cloudflare challenge (`cf-mitigated: challenge`) sa na
chance.sk detaile objavuje intermitentne (merané 25. 12. 2026: ~5 z 8 pokusov naprieč čerstvými reláciami;
zoznam nebol challenge-ovaný) – challenge sa neobchádza, zber stojí. Zlyhaný discovery (503/5xx,
malformovaný JSON, chybná štruktúra) sa neopakuje v tesnej slučke: backoff pred dispatchom
(`listRetryAt` + adaptívna pauza z `observe`). Pasívny transport (WS/stream) pre PREMATCH je neoverený.

## Úvodný stav a priebežné aktualizácie

Prvý `collect()` po prvom accep­te je snímka (BatchBuilder), potom delty. Kontinuitu drží brána
(OddsStore + epoch/seq); pri strate delta je zdroj nepoužiteľný, kým `resync()` nevyžiada snímku.
Čas potvrdenia (`confirmed_at`) je kotva: `started_at` (začiatok požiadavky) má prednosť pred
`captured_at`, ale len ak je konzistentný (`started_at <= captured_at`); prítomné a chybné `started_at`
záznam odmieta (`bad_capture_time`, žiadny tichý fallback) a žiadny čas nesmie predbehnúť lokálne hodiny
o viac než kanonické `CLOCK_AHEAD_SEC` (5 s, `ingestion/contract.py`). `observed_at` je lokálny čas
prijatia zdrojom – oddelený od kotvy potvrdenia. Testy `test_started_at_is_confirmation_anchor`,
`test_started_at_validation_and_observed_at`. Duplicitný upload je idempotentný
(`test_duplicate_accept_idempotent`), oneskorený requeue staršieho detailu sa zahodí
(`test_detail_requeue_older_ignored`). Zlučovanie je po výberoch (rovnaké natívne ID): cenu/stav nesie
novšie pozorovanie, sémantiku, roly, mená, `extra` a `note` vrátane `None` detail.
Stav trhu určuje zdieľané `market_status` zo zlúčených výberov. Chýbajúca povinná rola
(napr. pozastavená remíza) zablokuje celý výsledkový trh. Pri čiastočnom pokrytí zostáva starší čas trhu.
Ak novší detail toho istého trhu výber neobsahuje, uchovajú sa jeho natívne údaje bez roly.
Prehľad roly nemení. Pri strate významu trhu sa zrušia všetky jeho roly a trh sa neexportuje do arbitráže.
Detail s kotvou staršou než posledné pozorovanie zápasu sa celý ignoruje. Pri čase na úrovni trhu
by mohol prepísať novšiu cenu (`test_late_complete_detail_does_not_roll_back_newer_price`).
Health: `usable=False` bez spotrebovanej odpovede (`syncing`) a po HEALTH_TTL=30 s bez dávky store sám
označí zdroj za stale; `max_age=300 s` (kandidátsky TTL PREMATCH) exspiruje kurzy v moste.

## Prečo táto stratégia

Native-first rozhodovací záznam (podľa references/architecture.md):

- **Preskúmané natívne cesty a dôkazy:** anonymný `curl` na `https://www.chance.sk/kurzy` aj
  `https://www.tipsport.sk/kurzy` z proxmox2 aj z MacBooku vracia **403** (25. 12. 2026) – obe strany
  platformy vyžadujú prehliadačovú reláciu. Anonymný GET katalógu na chance.sk vrátil 403 aj v novembri
  2026 (vetva `feat/chance-ingestion`, INTEGRATION.md tamže). Detail chance.sk je navyše intermitentne za
  Cloudflare challenge (`cf-mitigated: challenge`, 403 HTML výzva) – pozorované naprieč čerstvými profilmi.
  Verejné dokumentované B2B/read-only API Chance sa nenašlo; licencovaný dodávateľ (Odds-API.io uvádza
  Chance.sk) je kandidát, nie overený zdroj – NEOVERENÉ.
- **Potvrdené blokery vs. hypotézy:** potvrdené = 403 bez prehliadačovej relácie (oba kanály), intermitentný
  CF challenge na detaile chance.sk. Hypotéza (nie dôkaz): že by natívny klient s inými hlavičkami prešiel –
  nebolo skúšané obchádzanie ani „pretláčanie“ challenge; podľa pravidiel repozitára sa challenge nerieši.
- **Porovnanie ciest:** natívny polling by pri ~1000 zápasoch a detailoch potreboval stovky požiadaviek/min
  bez akejkoľvek autorizácie a s CF challenge na detaile – nepoužiteľný. Browser karta (rovnaká architektúra
  ako produkčný Tipsport: automat -> CDP brána -> `/odds/v1` -> scanner) zbiera zoznam aj detaily z jednej
  relácie, s fail-closed STOP pri odmietnutí. Zvolená cesta: **browser-dependent výnimka**, rozsah =
  automaticky otvorená karta /kurzy kolektorom (nie ručné pohľady), prevádzkové overenie zatiaľ NEOVERENÉ
  (zber je default OFF – viď Známe obmedzenia).
- **Zdieľanie s Tipsportom:** parsovanie/klasifikácia sa znovupoužívajú z `surebet.bookmakers.tipsport`
  (zhodná štruktúra záznamov – dôkaz v VERIFICATION.md); site-specific ostáva routing hostu chance.sk,
  identita `ChanceSK`, URL origin a merge politika tohto zdroja.

## Znovupoužité spoločné komponenty

`BatchBuilder`, `OddsStore`, `/odds/v1` (`ingestion/wire.py`), `BaseChromeAdapter` pre bránu aj explicitný
export, kontrakt `surebet-odds/1`,
bridge/export a testkit; parsovanie detailu `tipsport/native_detail.parse_detail` a mapovanie/klasifikácia
`tipsport/mapping.fixture` (cez `chance/mapping.py`). Špecifické pre Chance: routing hostu, origin URL,
identita INFO, merge politika `cdp_source.CaptureSource`, GAPS a fixtures.

## Mapovanie na kontrakt

ID zápasu = `match.id` (string), ID trhu = `eventId` (detail) resp. `eventId` buniek (zoznam), ID výberu =
`cell.id`/`opp_id`. Šport: natívne `superSportId` -> scanner cez zdieľanú `tipsport/mapping.sport`
(16 soccer, 23 icehockey, 43 tennis, 7 basketball, 47 volleyball, 40 tabletennis, 20 handball, 188 esports;
o statné sa zbierajú ako `sport_unmapped`). Čas: `dateClosed` (ISO s zónou) -> `start`; potvrdenie
`confirmed_at` = kotva started_at/captured_at (viď vyššie), `observed_at` = lokálny príjem, `max_age=300 s`,
na úrovni trhov. Účastníci: z `nameFull` („domáci - hostia“), fallback `participantHome/participantVisiting`.
Posledná platná relatívna URL sa zachová pri oboch poradiach správ a dostane prefix `https://www.chance.sk`.
Klasifikované trhy (detail, capture 8834443): 38 trhov / 11 typov so sémantikou – víťaz riadneho času
(3-cestný, roly home/draw/away), dvojitá šanca, totals s .5 čiarami (over/under), periodové trhy 1.–3.
tretiny, btts; dôkaz pravidiel = zdieľané overené pravidlá Tipsportu nad identickými natívnymi kódmi
(eventStatId/labely). Neklasifikované typy (zoznam aj detail) ostanú s `semantics=None` + note s dôvodom –
viď COVERAGE.md „Sémantika trhov“.

## Konfigurácia, spustenie, testy

Zber: kolektor `tools/bet365-cdp/chance.mjs` (offline testy `test-chance.mjs`) v automate `main.mjs`
(site `chance` cez generický `siteLoop` s explicitným gate: karta sa otvorí len s povolenou centrálou –
`enabled===true`, `authoritative_source==='bookmakers.json'`, kladné desired/authorized/effective/technical
stropy); prevod na kontrakt: `surebet.bookmakers.chance.cdp_source.CaptureSource` na strane CDP brány;
scanner číta cez `BOOKMAKERS=chance` + `INGEST_REMOTE=chance=http://127.0.0.1:8780` (predvolene
`CDP_GATEWAY_URL`), token `INGEST_REMOTE_TOKEN`.
Gateway: `KNOWN_SITES` sa odvodzuje z kanonického registry (`registry.infos()` + existencia `cdp_source`,
AGENTS §2 – žiadny duplicitný zoznam). Chance sa registruje LEN s povolenou centrálou
(`authoritative_source=="bookmakers.json"` + `permits("chance")` + mode `cdp`); legacy režim ju nespustí
ani pri `--sites chance` (legacy `permits()` vracia True napriek veto). Legacy `AUX = {"chance.sk":
("chance", "tipsport")}` ostáva pre legacy kanály, ale pri registrovanej stránke `chance` sa aux
neregistruje. Bez samostatne povolenej ChanceSK zostane `chance` v `disabled` aj pri aktívnom AUX.
Offline testy:

```sh
cd "$(mktemp -d)" && PYTHONPATH=<repo> uv run --no-project --python 3.11 \
  --with-requirements <repo>/requirements.txt python -m surebet.bookmakers.chance.tests
python -m surebet.cdp_gateway.tests_chance
python -m surebet.ingestion evidence chance
python .opencode/skills/bookmaker-integration/scripts/check_integration.py chance
cd tools/bet365-cdp && node test-chance.mjs && node test-shared-contracts.mjs
```

Inspector: univerzálny `python -m surebet.inspector` číta `/odds/v1` export brány (kanál `ChanceSK`);
kompatibilita kontraktu overená `check_inspector.py` (VERIFICATION.md).

## Ladenie

`python -m surebet.ingestion status` (zdravie/pokrytie zdrojov), `python -m surebet.ingestion explain chance
<id>` (dôvody vyradenia), `ingest_status.json` bežiaceho scanneru; stav zdroja: `CaptureSource.status()`
(accepted/rejected kódy, fixtures/markets/selections, complete_details, last_error – pri `parse_error` len
typ výnimky, nie jej správa so vstupnými dátami). Typické poruchy: `third_party_origin` = upload s via;
`id_mismatch` = cesta a telo detailu sa líšia; `unknown_url` = cudzí host/path; `bad_capture_time` =
chýbajúci/nekonzistentný/budúci čas (aj started_at > captured_at); CF challenge = kolektor hlási blok,
zber stojí (neobchádza sa).

## Známe obmedzenia

- **Zber je default OFF (denied_403):** kanonický `surebet/source_budgets.json` nesie pre `chance`
  `active_restriction: "denied_403"` – statické veto, ktoré `enabled=true` v bookmakers.json neprebije
  (mení sa len revidovanou zmenou registra). Kým veto trvá, gateway Chance neregistruje, plán ju vedie
  v `disabled` a automat kartu neotvorí (guard v Node aj Gateway). Aktivácia vyžaduje odstránenie veta
  v registri + povolenie v bookmakers.json – koordinovaná zmena so správcom gateway, nie súčasť tohto PR.
- Reálny PREMATCH beh (tempo, pokrytie detailov, obnova po bloku) je NEOVERENÝ – kolektor je offline
  otestovaný (`test-chance.mjs`), gateway cesta offline overená reálnym ingest→plan→export
  (`tests_chance.py`), ale živý beh zatiaľ nebežal. Nasadenie len so súhlasom majiteľa z clean main.
- v3 pohľady (`POST /rest/offer/v3/offer`) nie sú zachytené – cesta ich neprijíma; stránkovanie zoznamu
  (`nextPage=true`) nie je v capture (capture mal celú ponuku v 1 stránke) – kolektor ho musí dolistiť.
- CF challenge na detaile je intermitentný – pri nasadení treba rátať s výpadkami detailov a STOP politikou.
- Trhy len zo zoznamu nemajú význam do detailu; odchod trhu z ponuky sa aplikuje len na úplných detailoch
  (GROUP_ALL), inak kurzy expirujú cez max_age.
- LIVE sa nezbiera; PulseScore zdroj `pulsescore:chance` sa po aktivácii adaptéra vypne (`replaces`).
- Pri trvalom dopyte v oboch skupinách nasleduje po troch `hot` jeden `wanted`. V rámci skupiny ide
  najskôr najstarší splatný detail. Rozpočet nemusí stačiť na obnovu všetkých pred uplynutím TTL.
- Cielená revalidácia (`createVerifyPoller`) nie je zapojená, požiadavka na obnovu môže vypršať.
  Settlement ostáva neoverený, prepojenia na vykonanie stávky a správa relácií sú mimo integrácie.
  Prehľad môže do dávky preniesť celý zápas vrátane detailných trhov.
