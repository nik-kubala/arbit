# Fortuna: lokálny validačný dashboard

Samostatná diagnostika nad existujúcimi `FortunaHTTP`, `PrematchEngine`, `FortunaLive`, parserom, modelmi a normalizáciou. Nie je to druhý scraper ani produkčný panel. Referenčný projektor číta pôvodné JSON polia nezávisle od parsera scrapera; porovnáva podľa ID, nie podobnosti názvov.

**Všetky športy a trvalé obnovovanie cez bežný Chrome:** [presný postup spustenia](../../docs/fortuna-spustenie.md). Sekcia **Browser** páruje rozšírenie a po výslovnom Start spúšťa automatickú navigáciu vlastných kariet s adaptívnym poolom. Na tento variant netreba produkčný scanner ani ručne otvárať každý zápas. Samotný OFFLINE dashboard a obnova stránky ešte žiadny online zber nespúšťajú.

## Spustenie

Z koreňa repozitára, po inštalácii existujúceho `requirements.txt` do `venv/`:

```bash
./venv/bin/python -m surebet.fortuna_validation --port 8768 --storage /tmp/surebet-fortuna-validation
```

Otvorte **http://127.0.0.1:8768/**. Port 8765 zostáva pre Tipsport receiver. Server nemá voľbu verejného hosta: binduje výhradne `127.0.0.1`. Ukončenie: `Ctrl+C`; rozpracovaný beh a WebSocket sa bezpečne zastavia.

Predvolený režim je **OFFLINE**. Načítajú sa sanitizované Fortuna fixtures z `surebet/fortuna/fixtures/`, nie surové `assets/*.har`. Spustenie dashboardu ani otvorenie Compare neposiela požiadavky Fortune. Nepoužíva `.env`, Telegram, stávkové transakcie ani produkčné `state.json`/históriu. Diagnostické referencie a behy sa zapisujú atómovo iba do zvoleného úložiska. Nepoužívajte ako úložisko produkčný pracovný adresár.

## Zápasy a všetky raw kurzy

- Vľavo je celý zachytený katalóg športov, kategórií a turnajov vrátane prázdnych položiek. Žiadny whitelist športov. OFFLINE katalóg je iba historický rozsah zachytených odpovedí, nie celá aktuálna ponuka Fortuny.
- Vyhľadávanie zahŕňa šport, ligu, názov aj ID; samostatne sa filtruje LIVE/PRE-MATCH.
- Vyberte zápas. Detail zachováva aj neznáme, nenormalizované a SUSPENDED trhy/outcomes. Filtre, skupiny a okno po 80 trhoch umožňujú prezerať veľké detaily bez tisícov súčasných DOM uzlov.
- Pri trhu sú pôvodné identifikátory, synthetic group, názvy, parametre, raw/parsed ceny, stavy, čas a zdroj; normalizácia vysvetľuje použiteľnosť v surebet engine. Kompletný raw payload je samostatne dostupný v detaile.
- **Open in Fortuna** otvorí samostatnú kartu. Ak zachytená štruktúra nemá SEO údaje, model vie poskytnúť iba všeobecný odkaz; dashboard si konkrétnu URL nevymýšľa.
- Polling obnovuje stav bez reloadu a ukazuje zmeny cien, nové/odstránené trhy, pozastavenie a STALE. Konečné testy LIVE majú vlastný ohraničený zber; režim BROWSER používa trvalý oddelený zber z rozšírenia. Stop ponechá dáta viditeľné, ale STALE.

Veľký existujúci golden detail `ufo:mtch:1xn-014` obsahuje **1 706 jedinečných trhov a 2 796 outcomes**. To sú namerané počty fixture, nie predpoklad z názvu zápasu. Väčšina extrahovaných HAR telies nemá čas odpovede: zobrazuje sa neznámy čas, nie dnešný čas.

## Porovnanie jedného zápasu

1. Vyberte zápas a otvorte **Compare**. Zobrazené sú scraper a referencia, ceny/stavy, časy, ID a rozdiely. Samotné otvorenie Compare je lokálne.
2. Pre nezávislú ručnú kontrolu použite **Open in Fortuna** a porovnajte konkrétne IDs/outcomes so zobrazenou stránkou.
3. Pre automatickú REST kontrolu zvoľte **LIVE VALIDATION**, potvrďte vedomý online beh a spustite kontrolu vybraného zápasu. Scraper načíta detail existujúcim klientom a následný samostatný GET vytvorí referenciu `INDEPENDENT_REST`. Oba GET sa počítajú do jedného limitu a používajú rovnaký limiter.
4. Alternatívne importujte v Compare nezávislú detailnú JSON odpoveď, HAR alebo referenčnú obálku. Import musí patriť konkrétnemu fixture ID; nejasné HAR s viacerými relevantnými odpoveďami sa odmietne. Existujúci import sa online kontrolou neprepíše.

Príklad obálky pre REST odpoveď získanú nezávisle v bežnom prehliadači (číslo času je Unix timestamp skutočného získania; ak chýba, použite `null`):

```json
{"source":"INDEPENDENT_REST","fixture_id":"ufo:mtch:…","captured_at":null,"markets":[]}
```

`markets` nahraďte **celým pôvodným detailným poľom**, nie výstupom nášho parsera. Prázdne pole vyššie opisuje formát, nie platnú referenciu neprázdneho zápasu. Pred importom odstráňte cookies/tokeny; server navyše sanitizuje citlivé kľúče, hlavičky, URL aj textové diagnostické vzorky.

### BROWSER: zachovanie natívnej odpovede, nie nezávislé stiahnutie

Po spárovaní a Start v **Browser** sa zdroj detailov prepne na rozšírenie. Bez výslovne importovanej referencie Compare vytvára nemenný pár **BROWSER_REST**: raw telo konkrétnej natívnej odpovede a modely/diagnostika parsera z toho istého získania, aj pri neskoršom WS alebo zmene názvu zápasu. Samostatný referenčný projektor umožňuje odhaliť chýbajúce/nesprávne parsované trhy, ale zdroj odpovede je spoločný. Toto nikdy neoznačuje ako `WEB_UI` ani `INDEPENDENT_REST`.

Výslovne importovaný referenčný podklad má v Compare prednosť pred týmto párom. Porovnáva sa s aktuálnou browser snímkou, zachováva vlastný zdroj a čas a nepovažuje sa automaticky za súčasné meranie. Neznámy čas alebo LIVE zmena mimo tolerancie preto ostáva INCONCLUSIVE.

Testy v režime **BROWSER** používajú už zachytené dáta, nespúšťajú druhý priamy zberač. Parser/Snapshot porovnáva nemenný capture pár; Freshness/WS používa aktuálny stav a skutočný čas, takže ukončený zber nemôže PASS cez starý baseline. Discovery bez známeho globálneho menovateľa a UI test bez skutočnej WEB_UI referencie sú INCONCLUSIVE.

Browser katalóg/detailné dáta sú v pamäti a nový Start ich resetuje. JSON/CSV výsledky nie sú úplná záloha capture. Po Stop zostáva BROWSER pohľad na staré dáta; čistý historický OFFLINE katalóg obnoví reštart servera. Export `/odds/v1/*` pre scanner ostáva zatvorený (gate `export_gate`), kým používateľ osobitne nepotvrdí scanner export v paneli. Kompletný postup a obmedzenia sú v [návode na spustenie](../../docs/fortuna-spustenie.md).

### Čo znamená dôkaz

- `WEB_UI`: zachytený vykreslený DOM; vždy len viditeľný/načítaný rozsah. Nie automatický dôkaz všetkých trhov.
- `INDEPENDENT_REST`: samostatná odpoveď s vlastným časom merania a nezávislou projekciou polí.
- `BROWSER_REST`: nemenný raw/model pár z tej istej natívnej browser odpovede; nezávislá projekcia parsera, nie nezávislé získanie dát.
- `LOCAL_HAR`: historická lokálna odpoveď. Overuje zachovanie dát parserom, nie dnešnú aktuálnosť ani webové UI.
- `MANUAL`/chýbajúca referencia: ručný alebo neoverený dôkaz; nezamieňa sa za UI/REST verifikáciu.

Rozdiely s neznámym časom, rozdielne načasované LIVE ceny mimo tolerancie 3 sekúnd a neoverené DOM významy sú **INCONCLUSIVE**, nie automaticky FAIL. Historické snímky môžu mať zachované všetky záznamy a napriek tomu INCONCLUSIVE kvôli neznámemu času alebo raw diagnostike. Test neskrýva tieto dôvody zeleným PASS.

## Väčšia vzorka a Tests

V **Tests** vyberte Discovery Validation, Full Market Snapshot, REST Overview Batching, REST vs Parser Comparison, Live WebSocket Validation, PRE-MATCH Freshness, Browser/UI Comparison alebo Full End-to-End Validation.

Pred štartom konečného testu sa zobrazia režim a limity. Predvolene 5 zápasov, 100 HTTP požiadaviek a maximálne 1 req/s. Pre priamy LIVE zber platia tvrdé stropy: 20 PRE-MATCH zápasov, 10 WS zápasov, 200 HTTP požiadaviek, 1 req/s. WS okno je predvolene 30 sekúnd, maximálne 120 sekúnd; štandardné webové spustenie používa predvolené okno. Žiadny konečný test automaticky nesťahuje tisíce detailov. BROWSER test iba vyberá vzorku už bežiaceho zberu; jeho samostatný pool/obnovovanie riadi sekcia Browser.

Pre automatickú vzorku nastavte napr. 10 zápasov / 60 požiadaviek / 1 req/s a spustite **Full End-to-End Validation**. OFFLINE spustí deterministické parserové a HTTP/WS mock scenáre. LIVE použije ohraničený zber a nezávislé REST kontroly; úplný katalóg nemusí byť v tomto rozpočte dosiahnuteľný. Online batching používa existujúci overview režim enginu a jeho konzervatívne správanie pri neúplnej dávke; overview sa nikdy neoznačí ako full detail. Discovery a batching skúmajú objavenú vzorku; cielenú kontrolu jedného ID vykonajte cez detail zápasu.

Beh zobrazuje priebeh, počet zápasov/trhov/outcomes, rozdiely, HTTP, req/s, čas, chyby a skutočné opakované pokusy. **Stop** zabráni ďalším požiadavkám; už rozpracovaný HTTP GET môže dobehnúť po svojom timeoute. Beží najviac jeden test naraz. HTTP 403/429 zastaví celý online beh bez automatického pokračovania či obchádzania ochrany. 5xx zostáva dočasná chyba podľa existujúceho API klienta; prvé zlyhanie sa nepočíta ako retry.

Informačný SockJS GET pred otvorením WebSocketu nie je dátová snímka. Jeho timeout alebo 5xx sa započíta do `info_failed`, ale nezablokuje samotný WS handshake. HTTP 401/403/429 alebo zastavený/vyčerpaný rozpočet WS neotvoria; diagnostika obsahuje konkrétny dôvod ukončenia.

## Výsledky, export a metriky

**Validation Results** filtruje typ/závažnosť, beh a iba chyby. Rozdiel obsahuje fixture/market/outcome ID, očakávané a skutočné hodnoty, absolútny rozdiel, oba časy, zdroj referencie, odkaz a sanitizované raw dôkazy. JSON export obsahuje aj behy; CSV má ochranu pred spreadsheet formulami.

Export tlačidlami **JSON/CSV**, alebo priamo:

- http://127.0.0.1:8768/api/export?format=json
- http://127.0.0.1:8768/api/export?format=csv
- pridaním `&run_id=ID` obmedzíte export na konkrétny beh.

**Metriky** rozlišujú `discovery_coverage`, `overview_coverage`, `full_detail_coverage`, `fresh_detail_coverage`. Discovery nemá v historickom/ohraničenom režime známy celkový menovateľ; percento zostáva neznáme. Ostatné percentá používajú iba objavené záznamy. Zobrazené sú počty, p50/p95/p99 veku a HTTP latencie, HTTP chyby, WS správy/min, sledované zápasy, špička RSS a rast pokrytia. Porovnanie behov zachováva ich rozdielny režim, rozsah a limity.

## Voliteľná browser/UI referencia

Reálne podmienky používania ani DOM Fortuny v tomto vývoji neboli overené. Preto neexistujú vymyslené predvolené selektory a tlačidlo Browser/UI si samo neotvára reálnu stránku. Vyhodnocuje explicitne importovaný `WEB_UI` záznam. Bez referencie je výsledok INCONCLUSIVE; čiastočný DOM nepotvrdzuje úplné pokrytie.

CLI podporuje uložené HTML aj voliteľný Playwright. Pozrite presné polia selektorov a limity:

```bash
./venv/bin/python -m surebet.fortuna_validation.browser_compare --help
```

Pre uložené HTML s vlastnou overenou konfiguráciou selektorov:

```bash
./venv/bin/python -m surebet.fortuna_validation.browser_compare --fixture-id 'ufo:mtch:SKUTOCNE_ID' --html /tmp/fortuna-detail.html --selectors /tmp/fortuna-selectors.json --out /tmp/fortuna-ui-reference.json
```

Bez `--captured-at` zostáva čas uloženého HTML neznámy. Vyrobený JSON importujte v Compare. `market_id_attr` a `outcome_id_attr` musia ukazovať na skutočné identifikátory; bez nich nevznikne spoľahlivé párovanie podľa názvu.

Po vlastnom overení podmienok a selektorov možno osobitne doinštalovať Playwright ≥ 1.48 (`./venv/bin/python -m pip install 'playwright>=1.48'` a `./venv/bin/python -m playwright install chromium`) a spustiť CLI s `--url`, `--selectors`, `--fixture-id`, `--allow-online`, `--max-requests` a prípadne `--headed`. Bez `--allow-online` navigácia nevznikne. Klient blokuje POST/iné zapisujúce metódy a WebSockety, kontroluje host každého subrequestu, zastaví pri 403/429 a má limit navigácie/scrollov/požiadaviek. Nepovolený CDN/analytics host zachytenie zastaví; výnimku možno vedome pridať cez `--allow-host`. Nepovoľuje login ani stávky. Tieto obmedzenia môžu zabrániť plnému vykresleniu reálnej stránky; použite potom nezávislý REST/HAR a ručnú kontrolu, nie obchádzanie ochrany. Nepreukázaná úplnosť DOM zostáva explicitná.

## Offline testy

```bash
./venv/bin/python -m surebet.fortuna_validation.tests
```

```bash
./venv/bin/python -m surebet.fortuna_validation.e2e
```

Prvý príkaz testuje golden dáta, nezávislú projekciu, rozdiely, časovú neistotu, raw zachovanie, bezpečnostné hranice, transport a runner. Druhý spustí skutočný Waitress/HTTP dashboard a skutočný `ValidationSource` + `FortunaLive` proti lokálnemu mock HTTP/WebSocket serveru. Overí 1 706/2 796, stránkovanie, všetkých osem dostupných testov v API, spustenie plného offline behu, export, stop a porovnanie behov. Žiadny z týchto príkazov nekontaktuje Fortunu. Celé existujúce offline testy projektu:

```bash
./venv/bin/python -m surebet.tests
```

Voliteľný skutočný Chromium test rozhrania (vyžaduje vyššie uvedený Playwright a Chromium; otvára iba vlastný localhost server):

```bash
./venv/bin/python -m surebet.fortuna_validation.e2e_browser
```

Overuje vyhľadávanie a poslednú stranu veľkého detailu, Compare, spustenie testu tlačidlom, výsledky, stiahnutie JSON, percentuálne jednotky, desktop aj mobil a chyby JavaScriptu. Externé požiadavky sú v teste blokované a znamenajú zlyhanie.

## Súčasné hranice

- OFFLINE zachytáva 38 športov a 67 záznamov zápasov, ale plné detaily iba piatich. Žiadny údaj o celosvetovej/current 100 % úplnosti.
- Väčšina HAR extrakcií nemá timestamp ani úplné SEO/účastnícke metadáta. Chýbajúce dáta sa nedopĺňajú odhadom; bez SEO môže odkaz viesť len na hlavnú stránku Fortuny, nie konkrétny detail.
- LIVE VALIDATION je ohraničený testovací beh, nie nepretržitý odber celej ponuky. V tomto vývoji nebol vykonaný proti skutočnej Fortune. Jeho výsledky/kapacitu/aktuálne endpointy musí potvrdiť explicitný ručný beh.
- Nie je overená úplnosť reálneho DOM, lazy-load sekcií ani podmienky browser automatizácie. Konfigurovateľný browser adaptér nepredstiera všeobecnú UI certifikáciu.
- Časovo vzdialené ceny, neznáme pravidlá riadny čas/predĺženie/push a neznáme typy zostávajú nejednoznačné; raw dáta sú viditeľné, engine normalizuje iba overené významy.
- Výsledky sú lokálna diagnostika, nie potvrdenie realizovateľnosti stávky či bezpečnosti surebetu.
