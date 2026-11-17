# Fortuna: automatický zber z Chrome a lokálny prehľad kurzov

Toto je browser variant **B**: navigačné karty rozšírenia objavujú zápasy, zberová karta sama odoberá verejné LIVE trhy cez jeden SockJS/STOMP socket a sťahuje REST detaily LIVE aj PREMATCH. Všetko prechádza CDP capture do jedného lokálneho dashboardu. Kurzy, chyby, Compare, metriky aj testy sú na **http://127.0.0.1:8768/**. Samostatný receiver na porte 8769 už nepoužívaj.

Dashboard nepúšťa produkčný scanner, Telegram ani stávky. Nespúšťaj kvôli tomuto postupu `python -m surebet.main`. Starý priamy scanner ukonči v jeho termináli pomocou `Ctrl+C`; paralelný zber nie je súčasťou tohto postupu.

## 1. Spusti dashboard

V termináli otvor koreň svojho checkoutu projektu. Ak si už v repozitári:

```bash
FORTUNA_REPO="$(git rev-parse --show-toplevel)" && cd "$FORTUNA_REPO"
```

Pri stiahnutom ZIP bez Gitu najprv otvor skutočný priečinok projektu cez `cd`; nevytváraj si vymyslenú cestu. Potom spusti:

```bash
./venv/bin/python -m surebet.fortuna_validation --port 8768 --storage /tmp/surebet-fortuna-validation
```

Otvoriť: **http://127.0.0.1:8768/**. Server binduje výlučne `127.0.0.1`. Port 8765 zostáva Tipsportu. Ukončenie servera: `Ctrl+C`.

Ak ešte nemáš `venv/`, vytvor ho cez Python 3.11 alebo 3.14 a nainštaluj existujúce závislosti, napríklad:

```bash
python3.14 -m venv venv
```

```bash
./venv/bin/python -m pip install -r requirements.txt
```

Samotné spustenie je **OFFLINE**: načíta lokálne sanitizované HAR fixtures a neposiela nič Fortune. Úložisko je oddelené od produkčných stavových súborov; nepoužívaj produkčný pracovný adresár ako `--storage`.

## 2. Nainštaluj a spáruj rozšírenie

1. V bežnom Chrome **125 alebo novšom** otvor `chrome://extensions` a zapni **Režim pre vývojárov**.
2. Klikni **Načítať rozbalené** a vyber priečinok `surebet/fortuna_feed/chrome_extension` v tomto checkoute. Aktuálne rozšírenie má verziu **0.3.3**; po aktualizácii klikni **Reload**.
3. Skopíruj jeho 32-znakové **ID** z `chrome://extensions`.
4. V dashboarde otvor sekciu **Browser**, vlož ID a klikni na tlačidlo párovania.
5. Dashboard zobrazí jednorazovo párovací token a receiver URL. Skopíruj ich do popupu rozšírenia otvoreného cez ikonu pri adresnom riadku; klikni **Uložiť**. URL musí smerovať na tento dashboard, predvolene `http://127.0.0.1:8768`.
6. Token nezverejňuj a nevkladaj do screenshotov/logov. Samotné uloženie nastavení ešte nespúšťa zber.

Po reštarte Python servera sa mení receiver identita aj párovací token: spáruj rozšírenie znova. Po aktualizácii rozšírenia ho obnov v `chrome://extensions`; neobnovuje automaticky starý zber. Po zmene Python kódu reštartuj dashboard.

## 3. Zapni automatický zber

V **Browser** ponechaj predvolené nastavenia, zaškrtni vedomé spustenie a klikni **Start**. Potvrď aj druhý bezpečnostný dialóg. Až toto je explicitné povolenie online prevádzky.

Rozšírenie vytvorí vlastné navigačné karty a jednu zberovú kartu. Z domovskej stránky, natívneho katalógu a pozorovaných odkazov objavuje športy, kategórie, ligy a zápasy; stránky detailov nenavštevuje. **Nemusíš ručne otvárať jednotlivé zápasy.** Športový whitelist ani výberové maximum zápasov nie sú nastavenia tohto zberu.

Po dokončení celého kola hľadania navigácia predvolene čaká 30 minút. Zberová karta počas pauzy naďalej obnovuje kurzy a odoberá LIVE trhy.

Predvolené riadenie:

| Voľba | Predvolená hodnota | Význam |
|---|---:|---|
| Počiatočný počet kariet | 2 | Navigačné karty po Start; zberová karta je navyše |
| Maximum kariet | 8 | Horná hranica adaptívneho navigačného poolu; rozsah 1–32 |
| Minimálny odstup navigácií | 2 s | Riadi otváranie stránok, nie počet natívnych HTTP požiadaviek |
| Timeout stránky | 45 s | Neúspešné načítanie sa vykáže, nie skryje |
| Pauza pred kolom hľadania | 1 800 s (30 min) | Pauza po vyprázdnení objavovacej fronty |

Adaptívny režim zvyšuje cieľ o jednu kartu najskôr po 60 sekundách zdravého zberu, ak zostáva práca a dokončené návštevy potvrdzujú priepustnosť. Pri opakovaných timeoutoch/chybách cieľ znižuje, minimálne na jednu kartu. V dashboarde vidíš cieľ, skutočný počet kariet, frontu, nárasty/zníženia a ich dôvody. Cieľom je čerstvé pokrytie, nie maximum spojení za každú cenu.

Nový default platí po reštarte dashboardu. Nastavenia Browser sa neukladajú do localStorage ani na disk; otvorený panel a bežiaci controller si však držia doterajšiu hodnotu v pamäti. Pred novým **Start** skontroluj pauzu **1 800 s**. Pri doteraz nameranom 17-minútovom kole to znamená približne 47 minút do ďalšej kompletnej návštevy ponuky; nejde o zaručenú lehotu objavenia nového zápasu.

Sťahovanie kurzov má oddelené adaptívne tempo: začína na 2 req/s, pri zdravom dopyte rastie bez pevného stropu a pri chybách či zvýšenej latencii klesá (minimum 0,2 req/s). Platí technický limit 16 súčasných REST požiadaviek a rezervácia 8 MB na každú z 48 MB fronty, teda pri prázdnej fronte najviac 6. Sleduj dlaždice **Zber kurzov**, **LIVE odbery** a **Brzdenie 429**; LIVE ostáva použiteľné iba pri potvrdenej snímke a kontinuite konkrétneho zápasu.

Voliteľný HTTP stop prah počíta **pozorované natívne požiadavky**. Nie je to tvrdý rate limiter všetkých požiadaviek webu: jedna stránka ich môže naraz spustiť viac a už rozbehnuté požiadavky môžu prah prekročiť. Sleduj req/s, latencie, chyby a oneskorené načítania.

## 4. Prezeraj všetky získané kurzy a chyby

- **Zápasy:** vyhľadávanie podľa športu, ligy, názvu a ID; LIVE/PRE-MATCH filtre; časy a úplnosť detailu.
- **Detail:** všetky získané raw trhy/outcomes, nielen trhy normalizované pre scanner. ID trhu a typu, synthetic group, línie, kurzy, stavy, pôvod a parser diagnostika. Zoznam má okná po 80 trhoch a filtre; nevynecháva zvyšok veľkého detailu.
- **Browser:** stav spojenia, vlastné karty, fronta, pokrytie, vek dát a incidenty zberu.
- **Validation Results:** chyby parsera, rozdiely a neisté výsledky; filtre a export **JSON/CSV**. Vypni filter iba FAIL, ak chceš vidieť aj INCONCLUSIVE a výpadky kontinuity.
- **Tests:** kontrola vybraného zápasu alebo nastaviteľnej vzorky bez spustenia druhého zberača.

Nové údaje sa premietajú bez reloadu. **OPEN/SUSPENDED** je stav trhu/outcome; **STALE** označuje nedôveryhodnú alebo starú snímku. Viditeľný historický kurz tým nezískava oprávnenie vstúpiť do surebet výpočtu.

**Zápasy s trhmi** počítajú všetky získané raw snímky vrátane PRE-MATCH a STALE. **Použiteľné LIVE** je samostatný, prísnejší počet s potvrdenou kontinuitou; nula neznamená, že chýbajú všetky raw kurzy. Natívne REST/WS sa zachytávajú aj v dedicated workeroch stránky. Úspešný číselný `fixtures/count` ani voliteľná 404 `sport/{id}/races` nie sú chyby; neznáma cesta zostáva v diagnostike raz na šablónu a skutočná REST chyba uvádza aj dôvodový kód.

## 5. Compare a testovanie vzorky

Vyber zápas, otvor **Compare** a prípadne **Open in Fortuna**. Konkrétny odkaz vzniká iba z pozorovaných SEO metadát/URL; ak chýbajú, aplikácia si detailnú cestu nevymýšľa.

Browser zber vytvára nemenný pár pôvodnej REST odpovede a jej parserového výsledku. Referenčný projektor číta pôvodné JSON polia samostatne, takže kontrola odhalí stratený trh/outcome, inú cenu alebo stav. Zdroj je však stále **tá istá natívna odpoveď**, označená **BROWSER_REST**. Nie je to nezávislé nové stiahnutie ani kontrola skutočne zobrazeného UI.

V **Tests** zvoľ **BROWSER**, test a maximálnu veľkosť vzorky. Full Market Snapshot / REST vs Parser porovnajú nemenný capture pár; Freshness / Live WebSocket hodnotia aktuálnu použiteľnosť, nie historický baseline. Testy BROWSER neotvárajú druhý Python REST/WS zber. Pre väčšiu vzorku zvýš jej limit vedome; zber medzičasom pokračuje podľa poolu. Browser/UI Comparison bez importovanej skutočnej `WEB_UI` referencie skončí **INCONCLUSIVE**, nie falošné PASS.

Pre nezávislú kontrolu importuj v Compare samostatný raw REST/HAR/WEB_UI podklad podľa [podrobného návodu](../surebet/fortuna_validation/README.md). Výslovne importovaná referencia má v Compare prednosť pred natívnym capture párom a porovná sa s aktuálnym browser stavom vrátane časov oboch meraní. Manuálny pohľad na oficiálnu kartu zostáva oddelený dôkaz. Nejasné ID alebo časové okno pri LIVE zmene cien znamenajú INCONCLUSIVE.

## 6. Zastavenie, bezpečnosť a obmedzenia

- **Stop** v dashboarde, alebo lokálny Stop v popupe, ukončí plánovanie a zatvorí iba vlastné karty. Cudzie karty ani kartu, v ktorej si ručne prešiel inde, nepreberá ani nezatvára.
- **429 je brzda:** tempo detailov sa zníži na polovicu a nové požiadavky/navigácie sa pozastavia podľa celočíselného Retry-After (5–900 s, inak 60 s), potom pokračujú. **403**, bezpečnostná výzva, blocked, odmietnutie WS mimo 429 či STOMP ERROR zber terminálne zastavia. Žiadne ďalšie transporty ani obchádzanie; nový beh vyžaduje tvoje nové výslovné rozhodnutie.
- Pri strate receivera/rozšírenia alebo capture kontinuity dáta prejdú do STALE. Staré ACK, iný fyzický socket ani oneskorený snapshot nedokazujú obnovenú kontinuitu.
- Nový **Start** a reštart receivera zresetujú browser katalóg a detailné snímky v pamäti. Predtým exportuj potrebné výsledky. JSON/CSV sú reporty nezrovnalostí s debug kontextom, **nie úplná záloha všetkých capture dát**. História samostatných validačných behov zostáva v izolovanom úložisku.
- Po Stop zostávajú browser dáta v dashboarde viditeľné ako STALE a scanner export sa vypne. Horný stav je neutrálne „zastavené“, nie „nestabilné pripojenie“; nejde o obnovenie použiteľnosti dát. Pre návrat k čistému historickému OFFLINE katalógu reštartuj dashboard.
- Rozšírenie číta verejné odkazy a samo vytvára verejné REST požiadavky/SUBSCRIBE v zberovej karte s pôvodom stránky. Neprihlasuje sa a nestávkuje. Cookies sa pri zberovom REST neposielajú; autorizačné/CONNECT hlavičky a citlivé polia vnorené v REST/WS JSON sa odstraňujú pred odoslaním na localhost a opäť v receiveri.
- Zberová karta je oddelená od navigačného poolu a jej LIVE odbery nezávisia od návštev detailov. Odovzdanie alebo zatvorenie karty vytvorí náhradu s novou kvalifikovanou snímkou; samotný počet socketov nezaručuje úplnosť.
- Globálny rozsah celej ponuky nie je známy len z navštívených stránok. Dashboard odlišuje discovery/overview/full/fresh detail coverage; lokálne percento nie je potvrdenie 100 % skutočnej Fortuny.
- Počet „zápasy s trhmi X z Y“ zahŕňa iba neukončené zápasy s modelom zo štruktúry. Ukončené LIVE a detaily bez modelu zostávajú uložené, ale vykazujú sa osobitne ako `fixtures_deleted` a `fixtures_detail_only`; panel dopĺňa „ukončené N“.
- Receiver má bezpečnostný strop **20 000 zápasov**; dosiahnutie je vykázaný limit, nie úplné pokrytie. Katalóg natívnych odkazov uchováva najviac 4 000 položiek. Jeden plán obsahuje najviac 2 000 LIVE market topics plus globálne topics a 600 detailov; nejde o dôkaz pokrytia nad týmito hranicami.
- Chrome môže karty na pozadí spomaliť; prejaví sa to vo freshness, timeoutoch a adaptívnom cieli.
- Používateľov Python WS log dokladá handshake **403 od Cloudflare**. Nedokazuje jeho presnú príčinu ani to, že bežný browser bude vždy prijatý. Počas vývoja sa skutočná Fortuna nekontaktovala; reálny beh spúšťa až používateľ.

Export pre scanner je predvolene zatvorený (gate dashboardu) a zapína sa až samostatným, vedomým potvrdením v paneli. Scanner ho potom číta cez `BOOKMAKERS=fortuna` a `INGEST_REMOTE=fortuna=http://127.0.0.1:8768` (koncové body `/odds/v1/sources` a `/odds/v1/changes`). Získané sú oddelené LIVE a PREMATCH zdroje: LIVE prijme iba individuálne potvrdené použiteľné zápasy, PREMATCH všetky trhy potvrdeného detailu budúcich zápasov s detailom starým najviac dvojnásobok cieľa (60/180/600/1 800 s podľa času do začiatku). Tento návod export nezapína a nemení `.env`.

## 7. Offline overenie po zmene kódu

Z koreňa repozitára:

```bash
./venv/bin/python -m surebet.tests
```

```bash
./venv/bin/python -m surebet.fortuna_validation.tests
```

```bash
./venv/bin/python -m surebet.fortuna_validation.e2e
```

Samotné rozšírenie má lokálny harness:

```bash
node surebet/fortuna_feed/chrome_extension/selftest.mjs
```

Skutočné Chrome E2E rozšírenia vyžaduje voliteľný Playwright s Chromium (nie runtime závislosť dashboardu):

```bash
./venv/bin/python -m pip install 'playwright>=1.48'
```

```bash
./venv/bin/python -m playwright install chromium
```

```bash
./venv/bin/python -m surebet.fortuna_feed.e2e
```

Tento beh používa iba loopback HTTP/WS mock, izolovaný Chrome profil a dočasnú kópiu rozšírenia. Samostatná brána `./venv/bin/python -m surebet.fortuna_feed.e2e --collector-only` kontroluje cross-origin REST s pôvodom stránky bez preflightu, poškodené telo a opakované získanie 1 706/2 796, LIVE41 zo zberového WS a LIVE/PREMATCH export bez návštevy stránok detailov. Celé E2E pridáva 429 pauzu/pokračovanie, izoláciu workera, náhradu odovzdanej zberovej karty, adaptáciu poolu, Stop, 403 a sanitizáciu. Neotvára skutočnú Fortunu. Samostatná vizuálna kontrola dashboardu: `./venv/bin/python -m surebet.fortuna_validation.e2e_browser`.

## 8. Historické overenie 0.2.1 (14. 11. 2026, pred cestou B)

| Kontrola | Výsledok |
|---|---|
| `surebet.tests`, Python 3.11 aj 3.14 | PASS vrátane Fortuna a existujúcich Tipsport regresií |
| `surebet.fortuna_validation.tests`, Python 3.11 aj 3.14 | PASS vrátane 16 browser/API regresií |
| Node harness rozšírenia 0.2.1 | PASS, 33 behaviorálnych scenárov vrátane chybových stavov a zániku generácie workeru |
| Skutočné Chrome E2E rozšírenia 0.2.1, Python 3.11 aj 3.14 | PASS, 218,89 s / 215,80 s; dedicated Blob worker, LIVE 41 trhov, REST diagnostika a neutrálny Stop; iba localhost HTTP/WS |
| Desktop/mobile Chromium dashboard (samostatné overenie 13. 11.) | PASS, 7,55 s; 1 706 trhov / 2 796 outcomes, vyhľadávanie, Compare, testy, výsledky a export |
| Izolované `surebet.main --demo --once`, Python 3.11 aj 3.14 | exit 0, 4 zápasy / 4 surebety; Telegram vypnutý |
| Dodatočná regresia priameho Python WS | PASS; 21 LIVE scenárov a 8 transportných regresií; 401/403/429 zastavia opakovanie aj následné REST referencie |
| Skutočný odmietnutý WS handshake na localhost | PASS; jedna odpoveď 403, `running=false`, `ws_http_403`, bez cookies a tela odpovede v logu/stave |

Chrome E2E overilo dynamický katalóg 38 športov, automatickú navigáciu, zachovanie všetkých 1 706/2 796 záznamov, natívne LIVE aktualizácie na 41 trhov z dedicated Blob workera a oknové vykreslenie 80 trhov. Súbežný stránkový socket zostal po ukončení workera živý; jeho ukončený market socket sa neobnovil. Číselný `fixtures/count` (760) ani očakávaná `races` 404 nevytvorili HTTP chyby, neznáma `catalog-metadata` zostala diagnostikovaná presne raz. Panel zobrazil tri zápasy s raw trhmi a jeden použiteľný LIVE; po Stop neutrálne „zastavené“, pričom všetky dáta zostali STALE. Overilo tiež adaptívny rast 2 → 3 karty, zníženie po timeoutoch, náhradu odovzdanej karty, nezatváranie cudzích/ručne prevzatých kariet a terminálne 403 bez ďalších požiadaviek. Citlivý testovací reťazec neprešiel ani HTTP ingestom pred sanitizáciou receivera.

Toto sú výsledky lokálnych fixtures a mockov, **nie dôkaz prijatia browsera, dostupnosti všetkých športov alebo reálnej kapacity Fortuny**. Proti skutočnej Fortune sa počas implementácie neposlala žiadna požiadavka.

Dodatočná oprava priameho Python klienta odstránila z logu a `ws.last_error` text handshake výnimky,
ktorý mohol obsahovať `Set-Cookie` a telo odpovede. Diagnostika zachová triedu výnimky a HTTP kód;
401/403/429 ukončia reconnect, zneplatnia staré LIVE ceny a zastavia ďalšie požiadavky daného
validačného behu. Prechodný timeout/500/503 informačného GET naďalej povoľuje pokus o WS.
Po tejto oprave opäť prešli celé testy projektu aj validátora na Pythone 3.11/3.14,
skutočné lokálne REST/WS E2E vrátane reconnectu a obe izolované demá.

## 9. Obnova po chybe receivera `http_500` (14. 11. 2026)

Traceback `TypeError: 'dict' object is not callable` z `FeedHub._do_rest` bol chybou lokálneho
receivera, nie odmietnutím Fortuny. Slovník a metóda mali rovnaký názov `_unhandled`; prvá
nezaradená verejná REST cesta preto zablokovala potvrdenie dávky. Rozšírenie bezpečne
pozastavilo navigáciu, ponechalo nepotvrdené správy vo fronte a v popupe hlásilo `http_500`.

Oprava oddeľuje metódu `_record_unhandled` od slovníka. Nezaradená cesta zostáva viditeľná
ako `rest_unhandled`, ale jej prijatie neblokuje ďalší katalóg ani detail. Neznáma odpoveď sa
pritom nevydáva za úspešne rozparsovaný zápas alebo kompletný detail.

Postup po aktualizácii Python kódu:

1. Ak zber ešte beží, zastav ho cez **Stop** v popupe.
2. Ukonči Python dashboard cez `Ctrl+C` a spusti ho znova príkazom zo sekcie 1.
3. Obnov stránku `http://127.0.0.1:8768/`.
4. V **Browser** znova spáruj rovnaké ID rozšírenia. Nový token vlož do popupu a klikni
   **Uložiť a overiť**. Starý token po reštarte neplatí.
5. Výslovne spusti a potvrď nový **Start**. Táto oprava nevyžaduje meniť limity poolu,
   preinštalovať rozšírenie ani vypínať Tipsport.

Po oprave prešli celé testy projektu a validátora na Pythone 3.11 aj 3.14, vrátane
16 browser/API regresií. Nová regresia kontroluje súvislý ACK, opakované doručenie bez
duplicitnej diagnostiky a následné získanie detailu s kurzmi. Skutočné Chromium E2E
(217,30 s) prijalo zámerne nezaradenú REST odpoveď a pokračovalo automaticky k detailu
1 706 trhov / 2 796 outcomes aj natívnemu LIVE toku bez HTTP 500 na ingeste.
Obe izolované demá skončili s exit 0 a vypnutým Telegramom. Všetko bolo overené offline
alebo proti localhost mocku; žiadna požiadavka nešla na skutočnú Fortunu.

## 10. Cesta B – overenie 0.3.0 (15. 11. 2026)

| Kontrola | Výsledok |
|---|---|
| `surebet.tests` a `surebet.fortuna_validation.tests`, Python 3.11.15 aj 3.14.9 | PASS; vrátane 29 feed a 17 browser/API regresií |
| Node harness rozšírenia 0.3.0 | PASS, 41 behaviorálnych scenárov; AIMD, 429, rezervácie, limit 16 až do spotrebovania tela a ukončenie vlastných spojení |
| Samostatná brána `fortuna_feed.e2e --collector-only` | PASS; ISOLATED world, cross-origin pôvod stránky bez OPTIONS, poškodené telo zahodené a znova získané celé, 1 706/2 796, LIVE41 a LIVE/PREMATCH export |
| Celé `fortuna_feed.e2e`, po review opravách | PASS, 205,41 s; 429 pauza a pokračovanie, bez náhrady zberovej karty počas pauzy, SPA odovzdanie zavrie vlastný WS a zachová natívny, worker izolácia, adaptácia, Stop, 403 a sanitizácia |
| `fortuna_validation.e2e_browser` | PASS; desktop 1280 aj mobile 375, vyhľadávanie, Compare, beh/výsledky/export, bez JS chýb a externej siete |
| Izolované `surebet.main --demo --once`, Python 3.11.15 aj 3.14.9 | exit 0; 4 zápasy / 4 surebety, Telegram vypnutý a stav iba v dočasných adresároch |

PREMATCH export má regresiu proti oživeniu odstráneného trhu či prepísaniu potvrdených cien prehľadovou cache: zdrojom zostáva posledný celý detail a jeho čas. Všetky uvedené kontroly boli offline alebo proti localhost mockom. **Nejde o dôkaz reálnej kapacity Fortuny, prijatia veľkého počtu LIVE odberov ani aktuálnosti celej skutočnej ponuky.**

Po aktualizácii používateľ reštartuje dashboard, v `chrome://extensions` obnoví rozšírenie 0.3.0, po reštarte znova spáruje nový token a potvrdí nový **Start**. Sleduje „Zber kurzov“, „LIVE odbery“, „Brzdenie 429“ a `fixtures_usable > 0`. Dashboard na 8768 sa počas implementácie nezastavoval ani nereštartoval; reálne overenie zostáva ručné.

## 11. Cesta B – overenie 0.3.1 (15. 11. 2026)

| Kontrola | Výsledok |
|---|---|
| `surebet.fortuna_feed.tests`, Python 3.11.15 aj 3.14.9 | PASS, 30 testov; očakávané aj skutočné 404, chýbajúce/null/nesprávne `fixtures`, zakázané odkazy a počty po DELETE/detail-only |
| `surebet.fortuna_validation.tests_browser`, Python 3.11.15 aj 3.14.9 | PASS, 17 browser/API testov; rovnaké odmietnutie neplatných navigačných cieľov |
| `surebet.fortuna_validation.tests` a `surebet.tests`, Python 3.11.15 aj 3.14.9 | PASS, celé offline suity |
| Node harness rozšírenia 0.3.1 | PASS, 44 scenárov; 300 s plného dopytu, zlomkové tempo 2,5 req/s pri tickoch 1 s aj 1,7 s a skutočná klasifikácia 404 v background module |
| `fortuna_feed.e2e --collector-only`, finálny pacer | PASS; 1 706 trhov / 2 796 outcomes, LIVE41, pôvod stránky, cross-origin bez preflightu, obnova poškodeného tela a PREMATCH/LIVE export |
| Celé `fortuna_feed.e2e` | PASS; automatická navigácia, 429 pauza/pokračovanie, worker izolácia, adaptácia, Stop, freshness, 403, ownership a sanitizácia |
| `fortuna_validation.e2e_browser` | PASS; desktop 1280 aj mobile 375, paging/search/Compare/beh/výsledky/export, hranica pokrytia 0,5 %, bez JS chýb a externej siete |
| Cielené pozorovanie panela v Chromium, oddelený dočasný server | PASS; zobrazená pauza 1 800 s, aktívne trhy 1 z 1 pri detail-only zázname a ukončené 1 → 2 v oboch prehľadoch; bez JS chýb |
| Izolované `surebet.main --demo --once`, Python 3.11.15 aj 3.14.9 | exit 0; 4 zápasy / 4 surebety, všetky štyri `TELEGRAM_*` prázdne, stav iba v dočasných adresároch |

Oproti pôvodnému návrhu `2 × rate` potrebuje zásobník ešte jeden token:
pri tempe 2,5 req/s a ticku 1,7 s samotný dvojnásobok v regresii vydal iba 148
namiesto približne 150 požiadaviek za minútu. `max(1, 2 × rate + 1)` zachová aj zvyšný
zlomok. Limit 16 inflight a rozpočet `collectorSlots` zostali nezmenené.

Reálny server počas overovania nikto nereštartoval; všetky nové kontroly boli offline
alebo proti localhost mockom, nie proti Fortune. **Reálna kapacita po oprave zostáva
neoverená.** Ďalší možný strop je rozpočet fronty: 48 MB / rezerva detailu 8 MB znamená
približne šesť čakajúcich detailov. Chýbajúce `fixtures` je tolerované podľa plánu, nie
dôkaz konkrétneho typu turnaja; presun zápasov pod iný kľúč by bol viditeľný iba na
`catalog_no_fixtures`.

Pre ručnú akceptáciu používateľ zastaví beh, reštartuje dashboard, obnoví rozšírenie
**0.3.1** v `chrome://extensions`, znova spáruje nový token a pred potvrdením **Start**
skontroluje pauzu **1 800 s**. Nastavenie sa drží v pamäti bežiaceho dashboardu, nie
v localStorage; existujúci proces si starú hodnotu zachová až do reštartu alebo ručnej
zmeny. Po približne hodine sleduje rast `collector_rate` nad 2,5, viac než jedno
`increases`, 429/`decreases`, obnovy PREMATCH tierov, 30-minútové navigačné pauzy,
šum štruktúrnych 404 a aktívny počet bez ukončených LIVE.

## 12. Cesta B – priepustnosť zberu 0.3.2 (15. 11. 2026)

Reálny beh 0.3.1 obnovoval PREMATCH tiery ~1,9× pomalšie než ciele (<1 h 114 s namiesto 60 s), hoci `collector_rate` vystúpil na 6,65 bez 429. Príčiny: krok zberu bežal iba na 1 s tick a rezerva 8 MB/slot v 48 MB fronte púšťala ~5–6 detailov za krok; plán navyše posielal všetky PREMATCH zápasy bez ohľadu na tier, takže AIMD by po odstránení stropu rástlo bez hranice.

| Kontrola | Výsledok |
|---|---|
| `surebet.fortuna_feed.tests`, Python 3.11.15 aj 3.14.9 | PASS, 30 testov; plán vynechá PREMATCH zápas mladší než jeho tier (RED pred opravou) |
| `surebet.fortuna_validation.tests_browser`, `surebet.fortuna_validation.tests`, `surebet.tests`, Python 3.11.15 aj 3.14.9 | PASS |
| Node harness rozšírenia 0.3.2 | PASS, 45 scenárov; zachytenie detailu hneď spustí ďalší krok, počas bežiaceho kroku nie (RED bez spúšťača) |
| `fortuna_feed.e2e --collector-only` | PASS; golden 1 706/2 796, LIVE41, pôvod stránky, bez preflightu, obnova poškodeného tela, export |
| Celé `fortuna_feed.e2e` | PASS po úprave dôkazu obnovy po 429: PREMATCH sa už nesťahuje dokola, preto obnovu dokazuje nová zberová karta a snímka LIVE jej session |
| Izolované `surebet.main --demo --once`, Python 3.11.15 aj 3.14.9 | exit 0; 4 zápasy / 4 surebety, všetky štyri `TELEGRAM_*` prázdne |

`fortuna_validation.e2e_browser` sa nespúšťal; panel sa nemenil. Reálny dashboard ani Fortuna sa počas zmeny nepoužili, **reálna priepustnosť 0.3.2 zostáva neoverená**. Pri ručnej akceptácii po reštarte dashboardu, obnovení rozšírenia 0.3.2 a novom spárovaní sledovať obnovy PREMATCH tierov voči 60/180/600/1 800 s, `collector_plan_fetch` (po úvodnom prechode iba zápasy po tieri, nie trvalo strop 600), `collector_rate` a 429/`decreases`.

## 13. Cesta B – reálny beh 0.3.2 a reštart Chrome (15. 11. 2026)

Reálny beh 13:02–13:19 (adaptívne 2 → max 20 kariet, odstup navigácií 1 s, timeout 25 s, pauza kola 1 800 s): vek detailu pri poslednom ingeste <1 h max 68 s / 60, 1–6 h 191 / 180, 6–24 h 595 / 600, LIVE REST 88 / 90; žiadny budúci PREMATCH zápas s trhmi nad exportnou vekovou bránou 2× tier. Ide o veky jednej koncovej snímky, nie namerané intervaly obnovy. Vek poslednej per-fixture WS zmeny mal p50 11 s; nie je to latencia doručenia zmeny. Približne 8,2 úspešných detailov/s podľa poslednej minúty, 0× 403/429, 0 chýb HTTP. Navigácia tvorila približne 25 z 31 HTTP req/s; prvý prechod pri zatvorení Chrome ešte nebol dokončený (1 380/1 669 cieľov). Odporúčanie: adaptívne 2 → max 8, odstup 2 s, timeout 25–45 s, pauza 1 800 s, HTTP stop-prah 0.

Po zatvorení Chrome ostal dashboard RUNNING so zamrznutými štatistikami: nový Chrome vymaže `storage.session`, rozšírenie je READY a hlási posledné `run_id`/`command_id` z `storage.local`, ale `BrowserController.control()` končil beh iba pri ERROR/STOPPED. Teraz ukončí beh každý neaktívny stav (nie STARTING/RUNNING/PAUSED) so zhodným `run_id` aj `command_id`, READY ako ERROR `extension_restarted`. Report predchádzajúceho Startu nový beh nezruší.

| Kontrola | Výsledok |
|---|---|
| `test_idle_report_for_current_start_ends_run` | RED pred opravou, potom PASS |
| `surebet.fortuna_validation.tests_browser` (18), `surebet.fortuna_validation.tests`, `surebet.fortuna_feed.tests` (30), `surebet.tests`, Python 3.11.15 aj 3.14.9 | PASS |
| Skutočný Chromium proti localhost mocku: beh RUNNING → zatvorenie a nové spustenie toho istého profilu | ERROR `extension_restarted` 0,5 s po zatvorení |
| Izolované `surebet.main --demo --once`, Python 3.11.15 aj 3.14.9 | exit 0; 4 zápasy / 4 surebety |

## 14. Drobné opravy 0.3.3 (15. 11. 2026)

- Browser panel už nemá pevné 900 s okno pre všetky PREMATCH zápasy. Používa existujúce `PREMATCH_TIERS` a bránu `2 × tier` ako scanner: 120/360/1 200/3 600 s. Nový detail obnoví čerstvosť; LIVE dôveru naďalej určuje `LiveSync`. Priamy REST validačný režim sa nemení.
- Navigáciu môže dokončiť iba prvý úspešný dokument pôvodnej cieľovej cesty capture generácie (HTTP 200/304). Porovnáva sa so stabilnou cestou capture, nie s `source.path`, ktorú `onUpdated` môže po presmerovaní zmeniť pred CDP loadom. Vedľajší iframe ani opakovaný load neposunie začiatok 4,5 s okna; HTTP chyba dokumentu zostane chybou. Opravený je reprodukovateľný mechanizmus falošného timeoutu, nie dokázaná príčina historického timeoutu gruzínskej ligy: jeho per-navigation história sa nezachovala. Limit timeoutu sa nezvyšoval a skutočné timeouty sa nepotláčajú.
- Úspešné `/structure/api/v1_0/codebook/timeFilters` a `/structure/api/v1_0/tournament/{id}/outrights` sa klasifikujú ako známe odpovede mimo spracovania (`rest_ignored`). Outrights nie sú zápasy a touto zmenou sa nepridáva ich parser. HTTP chyby aj neznáme cesty zostávajú v diagnostike; nejde o dôkaz úplného pokrytia ponuky.

| Kontrola | Výsledok |
|---|---|
| Regresie štyroch hraníc `2 × tier`, obnovenia novým detailom, dokumentu HTTP 500, opakovaných dokumentov a oboch poradí presmerovania/CDP loadu | RED pred opravami, potom PASS |
| `surebet.fortuna_validation.tests`, `surebet.tests`, Python 3.11.15 aj 3.14.9 | PASS; 19 browser a 30 feed testov |
| Node harness rozšírenia 0.3.3 | PASS, 47 scenárov |
| Celé `fortuna_feed.e2e`, skutočný Chromium iba proti localhost HTTP/WS, opäť po oprave identity dokumentu pri presmerovaní | PASS; golden 1 706/2 796, LIVE41, 429/403, adaptácia a vlastníctvo; 202,05 s |
| `fortuna_validation.e2e_browser` | PASS; desktop 1 280 px aj mobil 375 px, bez JS chýb a externej siete |
| Čerstvosť v skutočnom dashboarde, riadené hodiny a normálny scheduler ingest | Detail starý 1 000 s pri tieri 1 800 s nie je STALE; po 3 600 s je STALE; nový detail obnoví čerstvosť |
| Cielený Chromium smoke s iframe načítavaným každých 0,5 s | PASS; 3 dokončené navigácie, 124 iframe loadov, 0 timeoutov a 0 zlyhaní; iba localhost |
| Cielený Chromium smoke s HTTP 302 na inú verejnú cestu | PASS; 3 dokončené navigácie vrátane 2 presmerovaní, 0 timeoutov a 0 zlyhaní; iba localhost |
| Izolované `surebet.main --demo --once`, Python 3.11.15 aj 3.14.9 | exit 0; 4 zápasy / 4 surebety, všetky štyri `TELEGRAM_*` prázdne |

Bežiaci dashboard na 8768 sa počas opráv nereštartoval a skutočná Fortuna sa automatizovane nekontaktovala. Na použitie opráv zastav beh, reštartuj dashboard, obnov rozšírenie **0.3.3**, znova spáruj a potvrď nový Start. Staré diagnostiky sa spätne nemažú.

