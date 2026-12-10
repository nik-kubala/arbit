# Tipsport: jeden lokálny panel

Dashboard spája párovanie rozšírenia, zberač LIVE/PRE-MATCH, prehliadanie kurzov, validáciu a pôvodnú diagnostiku. Zber sa nezačne spustením Pythonu ani otvorením popupu: vyžaduje **Start v paneli**. Reálne požiadavky idú cez mostík v bežnom Chrome, pretože samostatný Python klient na Tipsporte dostáva 403.

## 1. Spustenie

Z koreňa projektu s nainštalovanými závislosťami:

```bash
./venv/bin/python -m surebet.tipsport_dashboard --port 8765 --storage /tmp/surebet-tipsport-dashboard
```

Otvor `http://127.0.0.1:8765/`. Flask + Waitress počúva iba na loopbacku; panel nepublikuj cez verejný proxy server. Samostatné príkazy `tipsport_feed.receiver` a `tipsport_feed.collector` už nie sú vstupnými bodmi.

- `--storage`: atómovo uložené validačné behy `run-*.json` a `references.json`. `/tmp` nemusí prežiť reštart počítača; pre trvalé výsledky zvoľ vlastný trvalý adresár.
- `--state-dir`: naučené limity a STOP marker; predvolene `~/.surebet/tipsport-coverage`. Tento adresár musí prežiť reštart. Nemeň ho na obídenie STOP markera.
- `--record FILE`: záznam pasívneho feedu; `--history FILE`: JSONL denník jeho zmien. Súbory ukladaj mimo repozitára. Ani jedna voľba nie je archívom celého aktívneho pokrytia.
- SIGTERM a Ctrl+C zastavia validačný runner, zberač/mostík, HTTP server a pasívny receiver. Po reštarte sa zber sám neobnoví.

Offline vývoj, bez Chrome a bez Tipsportu:

```bash
./venv/bin/python -m surebet.tipsport_dashboard --port 8775 --storage /tmp/surebet-tipsport-mock --state-dir /tmp/surebet-tipsport-mock-state --mock
```

MOCK má predvolene 20 LIVE a 200 PRE-MATCH zápasov. Voľby `--mock-live`, `--mock-prematch`, `--mock-rate-limit`, `--mock-retry-after`, `--mock-offer-cap` a `--seed` menia iba lokálny mock. Aj tu treba výslovný Start; párovanie je voliteľné. Nepoužívaj produkčný `--state-dir` na skúšky.

## 2. Rozšírenie 0.7.0 a párovanie

1. V bežnom Chrome otvor `chrome://extensions`, zapni režim pre vývojárov a načítaj rozbalený priečinok `surebet/tipsport_feed/chrome_extension`. Existujúcu inštaláciu po zmene kódu obnov.
2. V popupe skopíruj **Extension ID**. V paneli otvor **Browser**, vlož ID a spáruj rozšírenie.
3. Panel ukáže jednorazový token. Skopíruj ho do poľa **Token** v popupe, nastav **Receiver URL** na `http://127.0.0.1:8765` a stlač **Uložiť a overiť**.
4. Skontroluj spárovaný stav a dostupný receiver. Token neposielaj inému človeku, nevkladaj do URL ani do Git repozitára. Po skopírovaní ho môžeš v paneli skryť.

Token server drží iba v pamäti: po reštarte dashboardu sa páruje znova. Popup povoľuje iba lokálnu URL `http://127.0.0.1:port` alebo `http://localhost:port`; adresy s cestou či prihlasovacími údajmi sa odmietnu. Požiadavka rozšírenia potrebuje token aj presný pôvod spárovaného rozšírenia. Príkazy panela chránia vlastný Origin a CSRF token.

## 3. Výslovný Start a Stop

V **Browser** nastav tempo, zaškrtni potvrdenie a stlač **Spustiť zber**. Potvrď aj dialóg.

| Nastavenie | Predvolené / hranice |
|---|---|
| REST tempo | `auto`; ručne 0,2–10 req/s |
| Maximálne REST tempo | 4 req/s; povolené 0,2–10 |
| Detailné push odbery | `auto`; ručne 0–16 |
| Maximálne detailné odbery | 14 pri zapnutom prehľade, najviac 16 bez neho |
| LIVE prehľad | zapnutý; LE + LMEG zaberajú dva namespace sloty |
| REST pracovníci | 4; povolené 1–8 |
| Preferované supersporty | najviac 20 celých ID |

Kapacita je pevná: jedno fyzické spojenie, najviac 16 namespace odberov. Nastavenie odberov nie je dôkazom úplnosti pokrytia.

Po Starte rozšírenie otvorí **jednu vlastnú neaktívnu kartu `/live`**, vypne jej automatické zahadzovanie a spustí v nej mostík. Pasívny debugger túto kartu ignoruje. Panel prejde cez STARTING do RUNNING; počas 429 pauzy ukazuje PAUSED. Karta musí zostať otvorená a nesmie odísť z pôvodu Tipsportu.

**Zastaviť a zavrieť vlastnú kartu** zastaví zberač aj mostík a zavrie iba kartu vytvorenú týmto behom. Popup **Zastaviť zber** funguje aj pri nedostupnom receiveri. Štart je iba z dashboardu. Cudzie karty sa nezatvárajú. Ručné zatvorenie vlastnej karty, odchod z pôvodu alebo reštart service workera ukončí beh chybou; automatická obnova behu neexistuje.
Ak riadiaci kanál vráti 401 alebo 403, rozšírenie skončí s `authorization_lost`, zavrie iba vlastnú kartu a zabudne neplatný token. V popupe ho treba spárovať znova; automaticky sa beh neobnoví.

Nový Start vymaže pamäťové aktívne pokrytie aj Raw LRU a vytvorí novú identitu úložiska. Uložené validačné behy a referencie ostávajú v `--storage`.

## 4. Scanner export je samostatné rozhodnutie

Po každom Starte je **scanner export vypnutý**. Zapni ho v Browser až po kontrole dát a potvrď dialóg. Zapnúť sa dá iba počas aktívneho behu. Stop aj terminálna chyba ho vypnú.

`GET /coverage/export` používa schému `tipsport-coverage/2` a pole `scanner_export`. Pri vypnutom exporte ostanú dáta viditeľné v paneli, ale export maskuje `usable` aj potvrdenia kontinuity; provider vypnutý export odmietne. Prepnutie/reset mení exportnú identitu, takže scanner načíta nový úplný základ namiesto použitia starého kurzora.

V existujúcom scanneri pridaj `tipsportsk` do svojho zoznamu `PROVIDERS`; LIVE zapína `TIPSPORT_SK_LIVE=1`. URL ostáva na porte 8765. Predvolené podporované trhy sú `h2h,h2h_regtime,dc`; futbalové totals nie sú dôkazom potvrdených 90-minútových pravidiel. PRE-MATCH REST snímka sa nestane push-aktuálnou zapnutím exportu.

Lokálny scanner môže poslať `POST /coverage/refresh` s JSON `{"match_ids": [123]}` pre LIVE aj PRE-MATCH. Pri vypnutom exporte dostane 409. Ide o prednostnú obnovu, nie udelenie dôvery dátam. Verejné `POST /coverage/ingest` neexistuje: Outbox doručuje do úložiska v procese.

## 5. Zápasy, detail a Raw

**Zápasy** filtruj podľa LIVE/PRE-MATCH, supersportu, mena alebo ID. Katalóg a počty ukazujú prijaté dáta, nie nezávisle overenú úplnú ponuku. Detail zobrazuje zdroj, vek, push stav, trhy a výsledky po 80; výsledky možno hľadať podľa `event_id`.

- **Obnoviť** zaradí LIVE alebo PRE-MATCH detail prednostne do fronty. Neobnovuje push kontinuitu.
- **Otvoriť v Tipsporte** používa iba zachytenú URL; bez nej odkazuje na všeobecný pôvod, nevymýšľa slug zápasu.
- **Raw dôkazy** obsahujú sanitizovanú natívnu odpoveď, cestu, HTTP stav, čas a parsované trhy z toho istého získania.

Raw je iba pamäťové LRU: najviac 300 zápasov a 64 MiB JSON. Staršie/veľké položky môžu chýbať; nie je to chyba úplnosti CoverageStore ani trvalý archív. Nový Start LRU resetuje. Sanitizácia nenahrádza vlastnú kontrolu súborov pred zdieľaním; surové HAR môžu obsahovať cookies a session a nepatria do Gitu.

## 6. Compare, Overiť a Tests

**Porovnať** porovná uložený parsovaný pár s importovanou referenciou alebo nezávislou PRE-MATCH projekciou tej istej natívnej odpovede. Druhá projekcia je nezávislá od produkčného parsera, nie od samotného zachytenia odpovede.

**Overiť** vykoná samostatný PRE-MATCH GET cez existujúci mostík a spoločný guvernér. Výsledok je označený **cez mostík / INDEPENDENT_REST**; nie je to nezávislý sieťový transport. Nenahrádza pôvodný zachytený pár. LIVE nemá nezávislú referenčnú projekciu: výsledkom je REFERENCE_UNAVAILABLE, pretože by duplikovala LMStream.

Import povoľuje iba `LOCAL_HAR`, `MANUAL` a `WEB_UI`. `BROWSER_REST` a `INDEPENDENT_REST` prideľuje server, nemožno ich podvrhnúť importom. Import WEB_UI je dodaný dôkaz, nie automatické čítanie webu.

V **Tests** je osem testov: discovery, snapshot, batching, parser, websocket, freshness, browser a e2e. Zvoľ OFFLINE alebo BROWSER, počet vzoriek a prípadné ID. OFFLINE používa lokálne fixtures a izolované podprocesy s vypnutým Telegramom; nepreukazuje dnešnú ponuku. BROWSER vyhodnocuje zachytené páry a stav aktuálneho zberu. Úplný nezávislý katalóg chýba, preto BROWSER discovery ostáva INCONCLUSIVE. Tlačidlo Stop ukončí aj rozbehnutú skupinu validačných podprocesov vrátane ich potomkov.

BROWSER používa jednu nemennú vzorku zachytených párov pre kontrolu vybraných ID aj porovnanie; vytesnenie z LRU počas behu nesmie vybraný problém skryť. Test `browser` pri výslovne vybranom LIVE ID vráti adresné WRONG_MAPPING/INCONCLUSIVE, nie PASS za neoverený zápas.

Ukončenie OFFLINE kontrol zahŕňa aj ich vnorené procesové skupiny. Na macOS/Linux používa systémový `ps` na zistenie vlastných potomkov a potom SIGTERM/SIGKILL; `ps` musí byť dostupný v PATH.

Výsledky rozlišujú PASS, FAIL a INCONCLUSIVE. Identita, duplicity a strata položiek v potvrdenom kompletnom detaile sú FAIL; neznámy alebo asynchrónny čas znamená INCONCLUSIVE aj pri zhodných cenách. Zoznam má strop 2500 problémov a označí orezanie. V **Validation Results** filtruj problémy, porovnaj dva behy a exportuj JSON/CSV. Rozbehnutý beh prerušený reštartom sa pri obnove označí INCONCLUSIVE.

## 7. Brzdy a terminálne chyby

- **429 v zberači**: pauza `min(900, max(5, Retry-After alebo 60))` sekúnd. Automatické tempo sa raz za pauzu zníži na polovicu; ručné tempo sa nemení. Ďalšia 429 nevytvorí STOP marker ani naučený 429 strop. Po pauze sa zber a push odbery obnovia.
- **403 alebo iné odmietnutie handshake**: terminálny stop a `STOPPED-{host}.json`. Start vráti 409 s cestou markera. Marker po preverení okolností odstraňuje iba človek, nikdy automat.
- **Strata mostíka/karty/service workera**: terminálny koniec bez automatického opakovania; sama osebe nevytvára STOP marker.
- **Kapacitný rebrík**: 429 naďalej znamená STOP, lebo znehodnotí meranie. T1–T4 pri 429 naďalej pozastavujú meranie. Toto nie je zmena bezpečnostných pravidiel experimentov.

Panel ukazuje posledné chyby, aktuálne tempo, počet 429 bŕzd, zostávajúcu pauzu, frontu po termíne a pokrytie. Žiadne obchádzanie blokovania, rotácia identity či maskovanie požiadaviek neexistuje.

Rýchly Stop → Start ukončí starý mostík ešte pred čakaním na úložisko rozšírenia. Nový beh má vlastnú kartu, session aj identitu `run_id`/`command_id`; dobiehajúci poll ani teardown starého behu nesmie prevziať alebo zastaviť nový zber.

## 8. Diagnostika a kapacitné meranie

Staré stránky sú v sekcii **Diagnostika**: `/diagnostika`, `/odds`, `/prematch`, `/changes`, `/catalog`, `/overview`, `/status`. Pasívny `/ingest` a scanner `/snapshot` zostávajú samostatné od aktívneho CoverageStore. Ručné merania v popupe sú pod **Diagnostika (ručné merania)** a zachovávajú svoje podmienky.

Kapacitný rebrík si necháva autorizačný JSON, `--confirm-authorized`, čerstvý zoznam ID aj vlastné STOP pravidlá. Mostík priprav cez panelový Start s `slots=0`, `max_slots=0`, `overview=false`, aby panel nespotreboval vlastné odbery. Čerstvé pasívne `/snapshot` ID získaj zo samostatnej sledovanej LIVE karty: vlastná karta zberača sa pasívne nesleduje. Podrobný postup: [kapacitný test](tipsport-capacity-test.md).

## 9. Lokálne overenie a hranice dôkazu

Tieto príkazy nepoužívajú reálny Tipsport:

```bash
./venv/bin/python -m surebet.tests
```

```bash
./venv/bin/python -m surebet.tipsport_feed.capacity_ladder --verify
```

```bash
node surebet/tipsport_feed/chrome_extension/selftest.mjs
```

```bash
./venv/bin/python -m surebet.tipsport_dashboard.e2e_dashboard
```

Posledný príkaz používa Chrome for Testing iba proti localhost mocku. Overuje skutočné párovanie, Start/Stop, vlastnú kartu, 429/403, Raw a stránkovanie, validačný beh aj export. Syntetický počet zápasov alebo úspešný localhost test nie je dôkaz kapacity skutočného Tipsportu. Reálny beh spúšťa používateľ v bežnom Chrome; dlhodobé správanie neaktívnej vlastnej karty treba overiť jeho 15-minútovým behom.
