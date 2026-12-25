# Chance – integrácia

Adaptér: `surebet/bookmakers/chance/` · identita kurzov `Chance` (rodina `Tipsport`) · web https://www.chance.sk
Stav: overené na záznamoch (offline kontrakt + live overenie 1:1 kanála) · posledné overenie 25. 12. 2026
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

Chance.sk je druhý kanál rovnakej platformy ako Tipsport: overené naživo 25. 12. 2026 – zhoda 1043/1043 ID
zápasov v zozname (odpovede bajtovo identické okrem kurzov pohnutých medzi fetchmi) a 923/923 buniek kurzu
v párovom detaile fetched 5 s od seba (VERIFICATION.md). Adaptér preto zdieľa parsovanie a klasifikáciu
významu s balíkom `surebet.bookmakers.tipsport`, ale má vlastnú identitu `Chance`: produkčný Tipsport zdroj
cudzie originy zámerne odmieta (`third_party_origin` v `tipsport/cdp_source.py`). Engine rodinu deduplikuje
(`arbitrage._top_families`, páry len z rôznych rodín), takže Chance a TipsportSK sa nikdy nespária proti sebe
a čerstvé kurzy Chance držia rodinný slot, keď zber Tipsportu nestíha (expirované kurzy Tipsportu vypadnú,
Chance ich nahradí rovnakými cenami). Adaptér nahrádza starší PulseScore zdroj rovnakej identity
(`replaces=("pulsescore:chance",)`; `LEGACY_FAMILIES` už mapuje `"Chance": "Tipsport"`).

## Čo adaptér zbiera

PREMATCH (INFO.live=False, LIVE sa touto cestou nezbiera). Zo zoznamu `POST /rest/offer/v2/offer` všetky
zápasy so všetkými bunkami `oppRows[].oppsTab[]` (hlavička + čiastočné ceny; capture 25. 12. 2026: 1043
zápasov, 24 superšportov, 1803 trhov, 4205 výberov). Z detailu `GET /rest/offer/v3/matches/<id>` plnú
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
bez `nextPage`. Nový zápas = nové ID v zozname; zrušený zápas = chýba v novšom úplnom zozname (prune podľa
štartu 6 h). Nový/zrušený trh: len úplný detail s dôkazom GROUP_ALL (`complete=True`) je autorita rozsahu;
neúplný detail nič nemaže (staré kurzy expirujú cez `max_age`).

## Transport a protokoly

Browser-dependent výnimka (rovnaká ako produkčný Tipsport): anonymná karta `https://www.chance.sk/kurzy`
v Chrome automatu (`tools/bet365-cdp`), požiadavky `fetch()` v kontexte stránky s `credentials:'include'`
(serverová relácia JSESSIONID z /kurzy; bez nej API vracia 401/403). REST endpointy zdieľané s Tipsportom:
zoznam `POST /rest/offer/v2/offer?limit=3000`, detail `GET /rest/offer/v3/matches/<id>?fromResults=false`.
v3 pohľady `POST /rest/offer/v3/offer` zatiaľ nie sú zachytené vo fixtures – cesta ich neprijíma (fail closed).
Limity a STOP: tempo riadi zdieľaný AdaptiveRate s stropmi z centrálnej konfigurácie (bookmakers.json,
rovnako ako tipsport); pri 401/403/407/429/challenge kolektor zber zastaví a hlási bráne
`/__surebet_blocked`. Cloudflare challenge (`cf-mitigated: challenge`) sa na chance.sk detaile objavuje
intermitentne (merané 25. 12. 2026: ~5 z 8 pokusov naprieč čerstvými reláciami; zoznam nebol challenge-ovaný)
– challenge sa neobchádza, zber stojí. Pasívny transport (WS/stream) pre PREMATCH ne overený – NEOVERENÉ.

## Úvodný stav a priebežné aktualizácie

Prvý `collect()` po prvom accep­te je snímka (BatchBuilder), potom delty. Kontinuitu drží brána
(OddsStore + epoch/seq); pri strate delta je zdroj nepoužiteľný, kým `resync()` nevyžiada snímku.
Čas potvrdenia je `started_at` (začiatok požiadavky; fallback `captured_at`) – test
`test_started_at_is_confirmation_anchor`. Duplicitný upload je idempotentný
(`test_duplicate_accept_idempotent`), oneskorený requeue staršieho detailu sa zahodí
(`test_detail_requeue_older_ignored`), správa mimo poradia neprepíše novšie ceny (merge s filtrom `after`).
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
  (nasadenie vyžaduje koordinovanú zmenu gateway – viď Známe obmedzenia).
- **Zdieľanie s Tipsportom:** parsovanie/klasifikácia sa znovupoužívajú z `surebet.bookmakers.tipsport`
  (bajtovo identické payloady – dôkaz v VERIFICATION.md); site-specific ostáva routing hostu chance.sk,
  identita `Chance`, URL origin a merge politika tohto zdroja.

## Znovupoužité spoločné komponenty

`BatchBuilder`, `OddsStore`, `/odds/v1` (`ingestion/wire.py`), `RemoteAdapter`, kontrakt `surebet-odds/1`,
bridge/export a testkit; parsovanie detailu `tipsport/native_detail.parse_detail` a mapovanie/klasifikácia
`tipsport/mapping.fixture` (cez `chance/mapping.py`). Špecifické pre Chance: routing hostu, origin URL,
identita INFO, merge politika `cdp_source.CaptureSource`, GAPS a fixtures.

## Mapovanie na kontrakt

ID zápasu = `match.id` (string), ID trhu = `eventId` (detail) resp. `eventId` buniek (zoznam), ID výberu =
`cell.id`/`opp_id`. Šport: natívne `superSportId` -> scanner cez zdieľanú `tipsport/mapping.sport`
(16 soccer, 23 icehockey, 43 tennis, 7 basketball, 47 volleyball, 40 tabletennis, 20 handball, 188 esports;
o statné sa zbierajú ako `sport_unmapped`). Čas: `dateClosed` (ISO s zónou) -> `start`; potvrdenie
`confirmed_at` = started_at/captured_at, `max_age=300 s`, na úrovni trhov. Účastníci: z `nameFull`
(„domáci - hostia“), fallback `participantHome/participantVisiting`. URL zápasu sa po mapovaní prepíše na
`https://www.chance.sk` (zdieľaný fixture() prefixuje tipsport.sk). Klasifikované trhy (detail, capture
8834443): 38 trhov / 11 typov so sémantikou – víťaz riadneho času (3-cestný, roly home/draw/away), dvojitá
šanca, totals s .5 čiarami (over/under), periodové trhy 1.–3. tretiny, btts; dôkaz pravidiel = zdieľané
overené pravidlá Tipsportu nad identickými natívnymi kódmi (eventStatId/labely). Neklasifikované typy
(zoznam aj detail) ostanú s `semantics=None` + note s dôvodom – viď COVERAGE.md „Sémantika trhov“.

## Konfigurácia, spustenie, testy

Zber: kolektor `tools/bet365-cdp/chance.mjs` (implementovaný, offline testy `test-chance.mjs`) v automate
`main.mjs` (site `chance` cez generický `siteLoop`; karta chance.sk/kurzy); prevod na kontrakt:
`surebet.bookmakers.chance.cdp_source.CaptureSource` na strane CDP brány
(`python -m surebet.cdp_gateway serve … --sites …`); scanner číta cez `BOOKMAKERS=chance` +
`INGEST_REMOTE=chance=http://127.0.0.1:8780` (predvolene `CDP_GATEWAY_URL`), token `INGEST_REMOTE_TOKEN`.
Tempo kolektora: centrálna bookmakers.json (premietnuté do `chance_*` kľúčov) alebo legacy `chance_rps`
v config.json automate (predvolene 1/3/s); bez stropu sa nepýta (fail closed).
Aktivácia site `chance` v bráne (KNOWN_SITES + centrálny bookmakers.json s mode=cdp) je koordinovaná zmena –
viď Známe obmedzenia. Offline testy:

```sh
cd "$(mktemp -d)" && PYTHONPATH=<repo> uv run --no-project --python 3.11 \
  --with-requirements <repo>/requirements.txt python -m surebet.bookmakers.chance.tests
python -m surebet.ingestion evidence chance
python .opencode/skills/bookmaker-integration/scripts/check_integration.py chance
```

Inspector: univerzálny `python -m surebet.inspector` číta `/odds/v1` export brány (kanál `Chance`);
kompatibilita kontraktu overená `check_inspector.py` (VERIFICATION.md).

## Ladenie

`python -m surebet.ingestion status` (zdravie/pokrytie zdrojov), `python -m surebet.ingestion explain chance
<id>` (dôvody vyradenia), `ingest_status.json` bežiaceho scanneru; stav zdroja: `CaptureSource.status()`
(accepted/rejected kódy, fixtures/markets/selections, complete_details, last_error). Typické poruchy:
`third_party_origin` = upload s via; `id_mismatch` = cesta a telo detailu sa líšia; `unknown_url` = cudzí
host/path; `bad_capture_time` = chýbajúci/ budúci čas; CF challenge = kolektor hlási blok, zber stojí
(neobchádza sa).

## Známe obmedzenia

- **Aktivácia v gateway nie je súčasťou tohto diffu:** `KNOWN_SITES` v `surebet/cdp_gateway/gateway.py`
  zatiaľ neobsahuje `chance` a existuje legacy `AUX = {"chance.sk": ("chance", "tipsport")}` (druhý kanál
  Tipsportu, na maine uzavretý pre dáta ako `aux_not_exported`). Pri pridaní site `chance` by AUX kolídoval
  (markery z chance.sk by sa smerovali na aux kanál namiesto site) – aktivácia vyžaduje koordinovanú zmenu:
  pridať `chance` do KNOWN_SITES, odstrániť/premenovať AUX záznam a upraviť príslušné testy gateway
  (`test_chance_aux` a pod.). Bez toho zber neběží (fail closed).
- Reálny PREMATCH beh (tempo, pokrytie detailov, obnova po bloku) je NEOVERENÝ – kolektor je offline
  otestovaný (`test-chance.mjs`), ale živý beh zatiaľ nebežal; overené je offline spracovanie reálnych
  capture a live identita kanála. Nasadenie len so súhlasom majiteľa z clean main.
- v3 pohľady (`POST /rest/offer/v3/offer`) nie sú zachytené – cesta ich neprijíma; stránkovanie zoznamu
  (`nextPage=true`) nie je v capture (capture mal celú ponuku v 1 stránke) – kolektor ho musí dolistiť.
- CF challenge na detaile je intermitentný – pri nasadení treba rátať s výpadkami detailov a STOP politikou.
- Trhy len zo zoznamu nemajú význam do detailu; odchod trhu z ponuky sa aplikuje len na úplných detailoch
  (GROUP_ALL), inak kurzy expirujú cez max_age.
- LIVE sa nezbiera; PulseScore zdroj `pulsescore:chance` sa po aktivácii adaptéra vypne (`replaces`).
