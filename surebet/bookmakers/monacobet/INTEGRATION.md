# MonacoBetSK – integrácia

Adaptér `monacobet`, rodina PERIX, [verejná ponuka](https://kurzy.monacobet.sk/kurzy). Natívny test 13. 12. 2026, bez nasadenia. Verdikty: [VERIFICATION.md](VERIFICATION.md).

## Čo adaptér zbiera

PREMATCH: celý dostupný strom `categories/s` s príznakom `annex=4`, bez výberu dátumu, športov alebo typov stávok. Všetky položky `betMap` vrátane zamknutých a neklasifikovaných sa prenášajú. Neotvára sa účet, tiket ani LIVE prenos.

## Objavovanie zápasov a trhov

Verejná stránka vkladá iframe `ibet-monaco.dualsoft.bet`. V jeho zostave `main-J3ZFK5QE.js` sú cez `chunk-AOM7HEBD.js`, `chunk-RGQOUVSP.js` a `chunk-CNRDEDFN.js` dostupné volania katalógu a detailu. GET pod `/restapi/offer/sk/`:

1. `ttg_lang` → názvy tipov a trhov. `categories/s?annex=4` → zoznam športov s `id` a počtom `count`. Každý `count` musí byť nezáporné celé číslo (nie `true` ani `false`), inak je katalóg neplatný ešte pred načítaním športov. V každom kole sa presne rovnaké `id` spoja v poradí prvého výskytu a ich `count` sa sčítajú. Diagnostika `duplicate_sport_categories` uvádza počet opakovaných riadkov bez ich obsahu. Počet športov je jedinečný, celkový deklarovaný počet zápasov sa neznižuje.
2. `sport/<id>/desk?annex=4` → `esMatches` naprieč súťažami. Jedna odpoveď na šport, počet jedinečných ID sa porovná so súčtom z koreňa. Aj opakovanie celého počtu tak ostane viditeľnou medzerou, ak prehľad obsahuje menej zápasov. Nesprávny šport, duplicitné ID zápasu v prehľade alebo rovnaké ID pri rôznych športoch zneplatnia zdroj.
3. `matches/by-ids?annex=4&matchIdsToken=<id,id,…>` → detaily v dávkach do 160 ID. Ide o zoznam verejných ID, nie prihlasovací údaj. Overená veľkosť dávky, nie limit servera. Kontrola oproti `match/513778331?annex=4`: rovnakých 636 výberov. Príklady: [fixtures](fixtures/README.md).

## Transport a protokoly

Anonymné HTTPS/JSON, bez povinného prehliadača. Jeden `PoliteHTTP` a jedno vlákno pre katalóg, dávky, prioritu aj revalidáciu. Strop je minimum z 1 req/s (operátor 13. 12.), centrálneho stropu a počiatočného tempa. Shared AdaptiveRate môže spomaliť; `native_rate.json` a `ACCESS-STOP.backoff` patria len tomuto zdroju. Pri dočasnom zlyhaní sa čaká aspoň 30 s a do konca pauzy transportu.

Presmerovanie sa nenasleduje. HTTP 401/403/407/429, blokovanie, výzva alebo neplatný JSON zastavia klienta. `SUREBET_NATIVE_STOP_FILE` smeruje na `ACCESS-STOP` v trvalom pracovnom adresári zberača; aj starší `monacobet.ACCESS-STOP` bráni štartu. Pred obnovou musí prevádzkovateľ preveriť odpoveď, dodržať Retry-After a výslovne povoliť odstránenie STOP. Pri chybe stavu alebo schémy zdroj nie je použiteľný. Nespúšťať paralelný zberač.

## Úvodný stav a priebežné aktualizácie

`MonacoBet._cycle` opakuje snímky. Nepredpokladá bezstratový prúd. Starší `tmstmp` sa ignoruje, duplicitné alebo cudzie ID v odpovedi zneplatnia zdroj. Neprítomný detail: použije sa iba skutočne prijatý prehľad s `complete=False`; ďalšie trhy toho istého zápasu si zachovajú pôvodný čas najviac do TTL. Pri rozpore s počtom športu neprítomné zápasy nestarnú odznova. Po riadnom prechode vypadnuté ID zmiznú. Použiteľnosť vyžaduje úspešný detail, zdravý zber a neexpirované dáta; `ready(False)` až po prechode. Pri medzere v kontrakte `resync` vynúti snapshot. Časť prechodu nie je spoločný okamih potvrdenia.

Od druhého cyklu sa do voľných miest bežnej dávky doplnia najstaršie nezačaté zápasy z ostatných športov (aspoň 5 s od potvrdenia aj doplnkového či prioritného pokusu). Pred ďalšou bežnou požiadavkou má prednosť čakajúce C4 (do 64 ID), potom boost zo scannera (120 s) a čerstvý spoločný overlap `MonacoBetSK` s násobiteľom pod 1. Diagnostická zhoda sama nestačí.

Priorita: do 96 nezačatých zápasov starých aspoň 1,5 s s odstupom dávok aspoň 1,5 s. Zvyšok do 160 miest patrí nezačatým neprioritným detailom starým aspoň 12 s. Obe skupiny radí neskorší čas z potvrdenia a posledného doplnkového či prioritného pokusu; pri prioritách pripočíta 5 s × násobiteľ (boost 0). Vynechané ID ustúpi ďalším bez zmeny veku ceny. Ak všetky aktuálne priority pri poslednom pokuse chýbali a odvtedy neprešlo 5 s, ďalšia prioritná požiadavka sa neotvorí. Poradie pokusov je v pamäti, po vyradení zápasu sa zahodí. Nejde o garantovaný vek.

`POST /odds/v1/refresh` čaká na nový detail. Spoločný koordinátor po prenose do OddsStore vyhodnotí konkrétny trh aj ponúkaný výber, aj keď dve požiadavky zdieľajú detail zápasu. Chýbajúci výber v prijatom detaile, pozastavený alebo začatý zápas vrátia `not_found`. Naopak, vynechaný zápas v dávke (`error: detail_missing`) ani staršia odpoveď (`error: detail_older_than_current`) nedokazujú odstránenie. Neobnovujú cenu, nenahrádza ich prehľad a neznamenajú `unsupported`. Pri `timeout`, `source_unavailable` či chybe požiadavky platí rovnaký zákaz použiť starú cenu ako nové potvrdenie.

V skúmanej zostave bol `/live/delta` iba pre LIVE. PREMATCH používa snímky. Nezmenený úplný detail vrátane metadát a slovníka prenesie `confirmed` a `market_confirmed` namiesto celého zápasu. Zmena obsahu prenesie zápas; nejde o rozdielový protokol stávkovky.

## Prečo táto stratégia

`time/mob` pre 13. 12. vrátil 1 497 udalostí, kým koreň v inom okamihu 2 290. Športový prehľad obsahoval pri 513778331 len 69 výberov, denný 98. Natívna dávka poskytla detail bez nákladov samostatného GET na každý zápas. `matchWithBets` v skúške nevrátil použiteľný detail. Browser ani stream netreba na overenú cestu; zmeny medzi odpočtami možno minúť.

## Znovupoužité spoločné komponenty

`registry` nájde `INFO` bez ručného zápisu. `BaseHttpAdapter` spravuje jediný `BatchBuilder` pre
`prematch`. Zostavenie dávky aj resync prebiehajú pod rovnakým zámkom. Iný názov prúdu
nevyvolá novú snímku. Klient `PoliteHTTP`, časovanie cyklu a kontrola ACCESS-STOP ostávajú v adaptéri.

## Mapovanie na kontrakt

`mapping.fixture`: `id`, `home`, `away`, `leagueId`, `leagueName`, `kickOffTime` a `tmstmp` (ms → s). `sport_raw` zachová aj neznáme športy; `SPORTS` pomenúva len známe. `live` v budúcom zápase nie je dôkaz prebiehajúcej hry. Fázu určuje PREMATCH zdroj; most vylúči začaté zápasy. `status=0` a `blocked=false` sú nutné pre otvorený zápas, `s=U` pre výber. Trh je `bc:sv` (celý špecifikátor), výber `tt`, natívna bunka v `extra`. Popis sa hľadá cez `tt_sport` → `betCode`, nie cez `bc`. `confirmed_at` je čas prijatia z transportu; `max_age=120 s` nie je povolenie na publikáciu.

`brMatchId` je podklad pre BetRadar v `chunk-CNRDEDFN.js` (`getBRMatchStatisticUrl`, `lmtEnabled`). `refs.sportradar` vzniká len z kladného celého čísla a presnej zhody `sourceId=BR_<číslo>`. Nezhoda alebo duplicita v aktuálnej množine zápasov znamená `identity_conflict`; pri duplicite na oboch stranách, aj keď prišli v rôznych dávkach. Odstránenie kolízie nepotvrdzuje staré ceny. Samotná referencia neoveruje zápas: o účastníkoch, čase, športe a formáte rozhoduje spoločný Matcher.

| Podmienky | Význam | Dôkaz |
|---|---|---|
| Futbal S, 552:NULL, presne tt 1/2/3 s bpc 1574/1575/1576 a KI_1/KI_X/KI_2, popis 1x2 | WINNER, 3 možnosti, domáci/remíza/hostia v riadnom čase | `fixtures/labels.json`, `fixtures/detail.json`, [PERIX čl. 7 bod 3](https://info.monacobet.sk/wp-content/uploads/2026/05/PERIX_Herny-plan_kurzove-stavky_URHH2026_23022026_cista-verzia.pdf) – bez predĺženia a rozstrelu, aj možný iný určený čas; [dodatok](https://info.monacobet.sk/wp-content/uploads/2026/11/PERIX_Dodatok-c.2_Kurzove-stavky_30102026-doplnene.pdf) |
| Futbal S, 260:total=N.5, 229/230, bpc 773/774, GP_PLUS/GP_MINUS, 1st half - total | Súčet gólov prvého polčasu nad/pod polgólovou hranicou, bez remízy na čiare | `fixtures/labels.json` 229_S a 230_S výslovne hovoria o góloch v 1. polčase, `fixtures/detail.json`, ten istý plán PERIX čl. 2.1.8 ods. 2 (ii) a (iii) – počet gólov v určenom časovom intervale, čl. 7 bod 3 a 7.1 bod 1 (xii). |
| S: 681/287, 581/692/292, 587/695/294, 636/279/309 | Výsledok po polčasoch; dvojtip, stávka bez remízy a gól oboch tímov za zápas alebo daný polčas | `detail.json`, `labels.json`: 264/265, 611–614 výslovne určujú pri remíze kurz 1,00; čl. 7 bod 3, 7.1 bod 1 (xii). |
| S: 610/616/621, 265/270, 301/304/305 a 604 | Súčet gólov spolu alebo jedného tímu v zápase či polčase, dvojcestný handicap za zápas | `detail.json`, `labels.json`: 53877/53878 `HC 1 {+hcp}` a `HC 2 {-hcp}`, číslo je náskok domácich. Čl. 2.1.8 a 7.1 bod 1 (xii), (xv). |
| H: 562/585/592, 614/619/624; HB: 563/586/593, 615/620/751, 686 | Riadny čas: 1X2, dvojtip, bez remízy, súčet gólov celkom aj tímov. HB aj 1X2 prvého polčasu | `indoor.json`, `labels.json` vrátane 264/265 s výslovným kurzom 1,00; čl. 7 bod 3, 7.1 bod 1 (xii). Žiadna zámena s postupom či víťazom po rozstrele. |
| B: 558, 684, 263/268/273; 140, 150/362/364 | Riadny čas 1X2; prvý polčas 1X2 a body spolu/za tím; víťaz a body spolu/za tím s predĺžením iba pri explicitnom označení | `indoor.json`, `labels.json` s `incl. overtime` a odlišnými tipmi `OT`, čl. 7 bod 3. |
| V: 1213/383; TT: 1211/382 | Víťaz a súčet bodov celého zápasu, nie setov | `indoor.json`, `overview.json`, `labels.json` (`Winner`, `Total points`), čl. 2.1.8 a 7; nejde o časovo ohraničený zápas. |

Každý riadok vyžaduje presnú kombináciu športu, `bc`, špecifikátora, názvu skupiny a množiny `tt` s príslušným `bpc` a `tipTypeName` podľa `mapping.RULES`. Pri čiarach len polovičné hodnoty, žiadny odhad refundácie alebo delenia vkladu. Toto dokladá význam na strane PERIX, nie zhodu pravidiel pri predčasnom ukončení s iným prevádzkovateľom (najmä čl. 6 a 7.1). Tenis bez klasifikácie.

## Konfigurácia, spustenie, testy

V centrálnej konfigurácii je zdroj bez položky vypnutý. Po schválení Main: `monacobet` s `enabled=true`, `mode=native`, `workers=1`, `desired_max_rps=1`, `initial_rps=1`. Použiť `SUREBET_BOOKMAKERS_CONFIG` a samostatný zapisovateľný trvalý adresár, `SUREBET_NATIVE_STOP_FILE` ako absolútnu cestu v ňom, voliteľne `SUREBET_OVERLAP_FILE`.

PREMATCH vyžaduje schválenú proxy s vlastnou položkou `monacobet` v `proxies.json`. Chýbajúca, nečitateľná, vypnutá alebo neplatná konfigurácia zablokuje zber bez prechodu na DIRECT. Overenie trasy neruší `ACCESS-STOP` ani samostatný zákaz prístupu k účtu (`account_access_stopped=True`).

Producent: `BOOKMAKERS=monacobet python -m surebet.ingestion serve --port 8773`, bez vlastnej položky v `INGEST_REMOTE`. Odberatelia používajú `monacobet=http://127.0.0.1:8773` vo svojom `INGEST_REMOTE`, nie ďalší internetový zber. Zachovať existujúce zdroje. Na POST (boost, revalidácia) treba aj na loopbacku zhodný neprázdny `INGEST_REMOTE_TOKEN` na oboch stranách. Offline: `python -m surebet.bookmakers.monacobet.tests`.

## Ladenie

`python -m surebet.ingestion status` číta súbor zberača; `python -m surebet.ingestion explain monacobet <id> --url http://127.0.0.1:<port>` vysvetlí výber v bežiacom exporte. Pri medzere porovnať count, pending, zdravie, endpoint a vek konkrétneho trhu.

## Známe obmedzenia

Bez LIVE a bez dôkazu úplnosti trhov. Nie všetky ceny spĺňajú prísnejšiu publikačnú čerstvosť. Iné vyhodnotenia než doložené typy zostávajú bez sémantiky. [Merania](COVERAGE.md).

`max_age=120 s` slúži zberu, nie publikácii. V `2218f84` štandardne treba konkrétne potvrdené výbery do 30 s, pri ROI ≥ 10 % do 15 s, pri ROI ≥ 20 % navyše po zistení príležitosti (`surebet/publication.py:29–41,51–57`, `surebet/main.py:78–104`). Platí efektívna politika `defaults.freshness`. Ani úspešný detail iného zápasu, ani zápis do OddsStore či export kurzu nie je potvrdenie pre publikáciu.
