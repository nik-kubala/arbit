# Tipsport SK – integrácia

`TipsportSK`, rodina `Tipsport`. Táto vetva mení PREMATCH zdroj `prematch-cdp`. Jednotkou dôkazu nie je úspešný HTTP request, ale konkrétny ponúknutý výber. Predvolená konfigurácia **nezapína zber**. Výsledky nad archívmi a hranice overenia sú vo [VERIFICATION.md](VERIFICATION.md).

## Čo adaptér zbiera

PREMATCH z ponuky a detailov Tipsport SK vrátane neklasifikovaných športov, trhov a výberov. Výnimka: SRL/simulované zápasy. Bez limitu na Mirových osem športov či sedem dní; neznámy celkový počet nie je úplné pokrytie. Chance ani Tipsport CZ nie sú náhradným zdrojom cien.

Samostatný `live` z receivera používa LE/LMEG a verzie JSON Patch. Pasívne predzápasové snímky receivera nemajú potvrdenú kontinuitu, preto nie sú použiteľnými kurzmi. Ich pravidlá sa nemenia; pozri [protokol LIVE](../../../docs/tipsport-live-feed.md).

## Objavovanie zápasov a trhov

`POST /rest/offer/v2/offer` slúži na objavenie natívnych športov, súťaží, zápasov a dostupných pohľadov. Pokračovanie, odmietnutie, opakovaná alebo nečitateľná strana nie sú potvrdením úplného katalógu. `POST /rest/offer/v3/offer` žiada jeden `matchView` pre viac športov. Je to výrez ponuky, nie inventár zápasu. `GET /rest/offer/v3/matches/{matchId}?fromResults=false` nesie tabuľky, boxy a výbery jedného zápasu.

## Transport a protokoly

Produkčný transport je **fetch z vlastnej izolovanej karty `/kurzy`** v spoločnom prehliadači `browser@prematch` (`tools/bet365-cdp/main.mjs` `tipsportLoop`, `tipsport.mjs` `fetchExpression`) vo vnútri toho istého TipsportCollector, plánovača, rozpočtu a Gateway uploadu – žiadny paralelný scanner. Karta beží v samostatnom `BrowserContext` (vlastné cookies, žiadne zdieľanie s profilom), skripty stránky sú zakázané, sieťová brána pustí len navigáciu hlavného rámca a XHR/Fetch na `https://www.tipsport.sk` a každú požiadavku vrátane navigácie admittuje jediný `AdaptiveRate` Tipsportu (`createBudgetPermit`, `networkPaced`). Navigácia `/kurzy` založí serverovú reláciu (`JSESSIONID`, HttpOnly); zberač pred prvou požiadavkou overí, že cookie existuje (číta sa iba názov). Cookies sa neprenášajú medzi klientmi ani do súborov. Legacy klient `surebet/providers/tipsport.py` ostáva zakázaný mimo rozpočtu aj brány. JS odovzdáva Gateway surové telo a metadáta požiadavky (`tipsport-cdp-upload/1`). Bežný upload ide cez dávkovú frontu; pri aktívnej kontrole zberač potrebuje potvrdenie prijatia konkrétnej položky, nie len zaradenie do fronty. Scanner aj Inspector dostávajú ten istý `surebet-odds/1` kontrakt.

### Príčina pôvodného HTTP 401 a voľba transportu (6. 12. 2026 večer)

Produkčná odpoveď na anonymný `POST /rest/offer/v2/offer` (priamo, bez relácie, 21:36 CET) je JSON `{"statusCode":401,"errorCode":"SESSION_DOES_NOT_EXIST", "message":"Session (JSESSIONID/TOKEN) 'null'/'null' not valid …"}`. Príčinou 401 je **chýbajúca serverová relácia**, nie trasa, tempo ani výzva; hlavička `platform: WEB` (Mirova referencia) na výsledok nemá vplyv. Porovnanie piatich prístupov z proxmox2 (podrobne v [VERIFICATION.md](VERIFICATION.md)):

| Prístup | Výsledok na proxmox2 |
|---|---|
| A natívne priamo bez relácie | 401 `SESSION_DOES_NOT_EXIST` |
| B natívne priamo s reláciou z prehliadača | 181/181 × 200 za 5 min po zatvorení Chrome; vlastná natívna inicializácia `GET /kurzy` dostane Cloudflare výzvu, relácia teda vždy vyžaduje prehliadač a prenos cookies |
| C natívne cez proxy Tipsportu bez relácie | Cloudflare výzva (`cf-mitigated: challenge`) – cesta zastavená, s cookies sa neskúšala (obchádzanie výzvy) |
| D karta `/kurzy` priamo | 361/361 × 200 za 10 min pri 0,6 req/s (discovery, 200 pohľadov v3, 151 detailov) |
| E karta `/kurzy` cez proxy Tipsportu | relácia OK, 205 × 200 pri 1,0 req/s, potom 429 `API_RATE_LIMIT_REACHED` |

Zvolený je **D**: jediný klient pre inicializáciu aj API, reláciu spravuje prehliadač, existujúca infraštruktúra rozpočtu/účtovníctva kariet, bez závislosti od proxy. B by vyžadoval dva klienty a prenos cookies, E pridáva latenciu bez prínosu (limit je aplikačný, nie trasa).

**Vypršaná relácia.** 401 `SESSION_DOES_NOT_EXIST` po aspoň jednej úspešnej odpovedi v tej istej epizóde ukončí epizódu (`exit = 'session'`, záznam `last_session_expired`), karta sa zavrie a otvorí sa nová `/kurzy`. Nejde o zákaz ani o hlásenie bráne. Ten istý 401 na čerstvej relácii (žiadna úspešná odpoveď) je zákaz ako doteraz. Opakované krátke epizódy majú rastúcu pauzu 5 s … 15 min.

**Aplikačný limit tempa.** Pri 429 `API_RATE_LIMIT_REACHED` platí dlhšia z lehôt `Retry-After` a 60 s. Tempo okamžite klesne na 75 %; od vydania `2afa641` sa samostatný naučený strop nastaví na 90 % tempa pri limite (predtým 80 %). Naučený stav prežije reštart a strop sa môže po dvoch hodinách bez limitu zvýšiť o 5 %. Súbežné odpovede z tej istej skupiny rozbehnutých požiadaviek sa počítajú raz. Tretí samostatný limit v kĺzavej hodine alebo 429 bez tohto kódu zastaví zdroj cez bránu. Reálne: pri 1,0 req/s prišiel limit po ~205 s v experimente; v prevádzke pri 0,760 a 0,704 req/s. Presné okno ani maximálne udržateľné tempo nepoznáme. Po nasadení sa pôvodný strop neresetoval; správanie nového faktora pri ďalšom limite je overené offline, nie úmyselným vyvolaním ďalšej 429.

## Úvodný stav a priebežné aktualizácie

Discovery a plný detail sú úplná zberová vrstva; filtrovaný pohľad je aditívna rýchla vrstva. Nenájdený výber v pohľade sa nemaže. Čas štartu požiadavky určuje poradie pretekajúcich odpovedí; čas prijatia platí iba pre explicitne doručené údaje. PREMATCH kandidát má TTL 300 s, nie automatické 300-sekundové povolenie na publikáciu.

**Priorita cien.** Balík Tipsportu posiela v existujúcom pláne Gateway voliteľný `scheduling` fragment. Počíta iba ponúkané výbery, ktorých trh prešiel spoločnou klasifikáciou pre jednotlivé stávky; neznamená to zhodu zápasu ani povolenie na publikovanie. Rozlišuje posledný doklad z v2 a z konkrétneho pohľadu v3. Úplnosť trhu sa neopiera iba o vrátené bunky: čas trhu určuje aj jeho najstaršia bunka. Nový termín v poradí nikdy nemení `confirmed_at`.

V detailnej fronte majú prednosť overené zápasy s vhodnými trhmi, ostatné overené zápasy a potom vhodné trhy s menej ako 120 s do expirácie alebo už po nej. Pri splatnom trhu nepokrytom hromadnými odpoveďami nemusí detail čakať 600–3 600 s na obnovu štruktúry; tá istá žiadosť sa nespúšťa v slučke. Ostávajú rezervy na nové zápasy, neklasifikovanú ponuku a vzdialené štarty. Poradie deklarovaných pohľadov vychádza z doloženého pokrytia; nový pohľad dostane prvú skúšku. Žiadny obsah plánu nezvyšuje povolené tempo, nepotvrdzuje absentujúci kurz ani nezakladá overenú identitu.

## Prečo táto stratégia

Prevádzkové meranie referencie potvrdzuje, že jeden pohľad môže obslúžiť viac zápasov. Nepotvrdzuje, že lacnejšie nahradí každý detail, ani úplnosť výsledku pre všetky požadované športy. Preto má detail vlastnú kapacitu aj po získaní cien cez pohľad. Dve hráčske rodiny s opakovaným nulovým počtom mapovaných riadkov nie sú dôkaz neexistencie týchto trhov. Na diagnostiku patrí surová odpoveď a dôvod odmietnutia, nie zvyšovanie tempa.

## Znovupoužité spoločné komponenty

`AdaptiveRate` pre všetky operácie, spoločný plán Gateway pre priority, existujúca požiadavka C4 s lehotou pre aktívne overenie, `BatchBuilder`, `OddsStore`, wire, výpočet arbitráže, Review Queue a settlement brána. Tipsport vlastní iba pôvod a identitu buniek, voľbu pohľadu/detailu a preklad odpovede. Nepáruje si zápasy s ostatnými stávkovkami sám.

## Mapovanie na kontrakt

Natívna identita je `(matchId, eventId, oppId)`; `oppNumber` je označenie výsledku, nie identifikátor. Natívny typ, pohľad, tabuľka, box a jeho podmienky sa nesmú zamieňať za dobu hry alebo settlement. Zachovávajú sa natívne ceny aj pri pozastavení; neprístupný alebo neidentifikovateľný výber nesmie overiť tip. Dôkaz významu je v `mapping.py` a v archivovaných vstupoch, nie v samotnom názve pohľadu. Nejasný rozsah, účastník, jednotka či push znamená bez výpočtu; spoločná kontrola nevydá neoverené pravidlá za kompatibilné.

Účastnícke ID z `homeParticipants` / `visitingParticipants` sú lokálne pre Tipsport. O ich poradí rozhoduje začiatok požiadavky obsahujúcej tento dôkaz, nie príchod poslednej hlavičky zápasu. Zoznam bez údajov o tímoch nemení predchádzajúci dôkaz; novší detail bez tímov ruší staré ID. Výmena alebo strata ID je obsahová zmena, nie cenové potvrdenie.

V produkčnej vzorke 8. 12. mali Genk – OH Leuven (`8319350`) aj Coventry – Aston Villa (`8285862`) identifikátory tímov, súťaže a ročníka, no prázdne externé `refs`. Smer, súťaž a čas zodpovedali [rozpisu Pro League](https://www.proleague.be/wedstrijden/seizoen-2026-2027-jupiler-pro-league-14-krc-genk-vs-oh-leuven-716) a [rozpisu Premier League](https://www.premierleague.com/en/news/4743152/fixture-amendments-for-premier-league-matches-in-december/). Ani jedna stránka nepriraďuje obe natívne ID stávkových zdrojov k spoločnému ID. Dôkazy sú v existujúcich návrhoch Review Queue `rq_dfe0cd12cee00e02` a `rq_21135c50934b49aa`; oba ostali `pending`, nie automaticky overené.

## Konfigurácia, spustenie, testy

Produkčný záznam v centrálnom `bookmakers.json`: `enabled: true`, desired 10 req/s (strop, nie cieľ), `initial_rps: 0.5`, `workers: 1`; trasa v `proxies.json` výslovne `enabled: false, mode: "direct"`. Technický strop ani súhlas operátora nie sú doloženým povolením Tipsportu. Nasledujúce príkazy sú offline:

```sh
python -m surebet.bookmakers.tipsport.tests_replay
python -m surebet.bookmakers.tipsport.replay_eval surebet/bookmakers/tipsport/fixtures/replay
python -m surebet.bookmakers.tipsport.tests_gateway_wave
node tools/bet365-cdp/test-tipsport.mjs
node tools/bet365-cdp/test-adaptive-rate.mjs
python -m surebet.cdp_gateway.e2e --sites tipsport   # localhost mock vrátane relácie /kurzy
```

## Ladenie

Rozlišovať nedoručenie, neplatnú štruktúru, pozastavenie, prázdny pohľad a platné cenové pozorovanie. `python -m surebet.ingestion evidence tipsport` opisuje obsah nahraných vstupov – nie aktívnu ponuku stávkovky. CDP interne prenesené a dekódované bajty nie sú meradlom úspor upstream prevádzky.

Pri odmietnutí zapisuje zberač do `tipsport-state.json` iba `last_denial`: čas prijatia (Unix s), operáciu, metódu, cestu bez query, status a `retry_after_sec`, pri odpovedi s HTTP stavom aj `http_status`, typ obsahu bez parametrov, začiatok požiadavky, syntakticky overený `cf_ray` a aplikačný kód `error_code` (len `[A-Z0-9_]`, z JSON tela do 2 000 znakov). Pri `status: challenge` nové záznamy rozlišujú explicitnú hlavičku (`signal: cf_mitigated`) od HTML namiesto očakávaného JSON (`signal: html_instead_of_json`). V oboch prípadoch ostáva STOP. Neukladá sa telo, hlavičky relácie ani cookie. Zákaz v Gateway nie je ďalšia nezávislá vzorka odpovede.

**Produkcia, 6. 12. 2026 11:27 CET.** Na `proxmox2` je `e5ae480441744b9c7f50f829abd0a1398648e024` nainštalovaný a vybraný pre najbližší štart `automat@prematch` (`zzzzzzzzz-tipsport-diagnostics.conf`, mení iba `WorkingDirectory`). Natívny test tejto revízie prešiel pod účtom služby v sieťovom priestore iba s loopbackom. Spoločný proces PID 2364133 stále používal `4c11e164d8ce`; kvôli vypnutému Tipsportu nebol prerušený zber Niké, SYNOTtipu ani Stake. PID všetkých ôsmich kontrolovaných jednotiek vrátane guardu sa pri nasadení nezmenil. Návrat pred reštartom: odstrániť iba tento drop-in a znovu načítať definície jednotiek, nie zasahovať do stavu zdrojov.

Centrálny plán: Tipsport povolený, strop 10 req/s, priama trasa, proxy vypnutá. Gateway: `challenge`, prijaté dávky 0; Scanner: 0 zápasov, 0 mapovaných trhov, 0 kurzov; Inspector: bez riadka `TipsportSK/prematch`. Posledný incident je stále pôvodný `POST /rest/offer/v2/offer` o 10:25:56.609 CET; presný HTTP kód ani typ odpovede sa spätne nedajú určiť. Pri nasadení neprebehla žiadna požiadavka na Tipsport. Súvislý zber nezačal, preto nie je 15-minútové okno tempa, spotreby ani čerstvosti Tipsportu. Pred obnovou je potrebné potvrdenie poskytovateľa pre konkrétny automatizovaný produkčný prístup; čas, centrálne `enabled` ani otvorená stránka nie sú potvrdením.

**Produkcia, 6. 12. 2026 12:06:39.763 CET.** Po uplynutí uloženej pauzy a po operátorskom potvrdení súhlasu poskytovateľa sa vykonalo jediné `surebetctl resume tipsport`. Bežiaci `e5ae480` poslal rovnaký discovery POST priamo, bez novej relácie a bez proxy. Výsledok: **HTTP 401**, bez `Retry-After`, nie neurčité `challenge`. O 12:06:39.766 Gateway znovu zastavila iba Tipsport (`auth_required`). Pôvodný aj nový záznam sú zachované; prvý je v `/root/surebet-tipsport-authorized-direct-gkyuj0wv/pre-resume.json`. Telemetria: jedna požiadavka, následne 0 req/s, regulátor 0,42/s, hard 10/s, žiadna prijatá dávka, žiadny trh v Scanneri ani v Inspectore. Služby sa nereštartovali.

Lokálna referencia Mirovho zberača robí rovnaký discovery POST a JSON, ale až po načítaní `/kurzy`, vo vlastnom profile a v kontexte stránky. Prehliadač spravuje reláciu a pravidlá pôvodu; priamy klient reláciu neprenáša. Po 401 sa v tejto fáze neskúšal iný profil, prenos relácie ani proxy. Večerné experimenty (sekcia „Príčina pôvodného HTTP 401“) ukázali, že odpoveď je `SESSION_DOES_NOT_EXIST` – chýbala serverová relácia. Typ tela produkčnej odpovede z 12:06 sa neuložil; súčasný kód uchováva číselný status, typ MIME bez parametrov, `cf_ray` a `error_code`, nie celé hlavičky ani telo.

Pri ďalšom odmietnutí zapíše zberač do `last_denial` aj začiatok a koniec požiadavky a, ak ho server poslal, syntakticky overený identifikátor `cf_ray` a aplikačný `error_code`. Slúžia poskytovateľovi na dohľadanie konkrétnej odpovede. Neprítomné identifikátory sa nedomýšľajú; staršie incidenty sa spätne nemenia. Neukladajú sa cookies, celé hlavičky, parametre URL ani telo odpovede.

**16:32 CET – diagnostika aktívna.** `automat@prematch` načítal `b3aee4bcb504` (zahŕňa `b572e8e`), PID 2945859; guard, ďalších šesť sledovaných služieb a zákaz `auth_required` ostali pri reštarte nezmenené. Pred reštartom telemetria discovery ukazovala 1 štart, 1 odpoveď, 1 odmietnutie, latenciu 125 ms; v3 aj detail mali 0 štartov. Prenesené bajty na sieti neboli merané. Po reštarte žiadna prijatá dávka, bez 30-minútového okna. Varianty s prenesenou reláciou či inou trasou neboli testované proti odmietajúcemu endpointu.

Presmerovanie REST endpointu (HTTP 3xx, `redirect: 'manual'` vykonané v stránke) sa hlási ako `status: 'redirect'` a spracúva ako odmietnutie (zákaz zdroja bránou): je to dôkaz odmietnutia prístupu, nie sieťová chyba – nie je dôvod opakovať dopyt (precedens Tipos 302 → `offline.etipos.sk`, kde opakované sledovanie presmerovania vracalo údržbovú HTML stránku). Response bez presmerovania, ktorej telo je HTML namiesto JSON, ostáva `challenge`.

Pred vytvorením karty vyžaduje adaptér `SUREBET_PROXIES_FILE` s vlastnou položkou `bookmakers.tipsport`. Výslovný priamy režim vyžaduje súčasne `enabled: false` a `mode: "direct"`; samotné vypnutie proxy, chýbajúci súbor ani chybná konfigurácia priamy režim nepovolia. Uložený host, port ani referencia na tajomstvo sa pri výbere priamej trasy nepoužijú; izolovaný kontext dostane `proxyServer: 'direct://'`. Pri autentifikovanej proxy tento adaptér naďalej skončí pred navigáciou (`assertTipsportRoute`). Výber trasy nemení povolenie zberu, rozpočet ani spracovanie odmietnutí. Dokument `/kurzy` s 401/403/407/429, presmerovaním alebo výzvou (`ResourceLedger`, `checkLanding`) je zákaz zdroja cez bránu; výzva sa nerieši ani neobchádza.

## Prevádzka na proxmox2 a návrat

Vydanie z 7. 12. 2026 20:46 CET: brána, Scanner, Inspector a `automat@prematch` na `2afa64174d95bb2ed8be264cd9ac73dc34308d5e`. Prvé tri používajú `PYTHONPATH`, automat `WorkingDirectory` z príslušného vydania. Samotný `ExecStart` s cestou k staršiemu venv neurčuje verziu importovaného kódu. Transport, priama trasa, `initial_rps: 0.5`, jeden pracovník a kandidátske TTL 300 s sa nemenili.

Samostatná výmena Scannera 7. 12. o 22:38: `0b7aa6c34091d7363402a2c6db6b0fba7cff3123` na základe `81b9738c017a46e9299f907acb087e5c19b49863`. Verzia vyžaduje úspech každého povinného overenia podľa `(bookmaker, fixture, market, selection)`, nie iba novú odpoveď pre zápas. Návrat tejto výmeny: po overení, že neprebehlo novšie vydanie, odstrániť **iba** `/etc/systemd/system/surebet-server-scanner.service.d/zzzzzzzzzzzzzzzz-tipsport-optimization.conf`, vykonať `systemctl daemon-reload` a reštartovať iba `surebet-server-scanner` pri aktívnom guarde. Záloha `/root/backup-tipsport-scanner-Dv1d7Ngg`; návrat na `81b9738` opäť pripustí pôvodnú chybu pri zlyhaní C4.

Inspector `5adefd972c785cdf387c9be7b01895497d0f59b0` používa ten istý základ `81b9738`. Pri aktívnom hľadaní odovzdá neoverené diagnostické skupiny z hlavného PREMATCH profilu do Review Queue, najviac osem nových zápasov za minútu. Ponechá pôvodné ID, súťaže, účastníkov, výkopy, orientáciu a dôvody neistoty. Nezapisuje do registra identity. Návrat vypne len priebežný zápis: po kontrole účinnej verzie odstrániť vlastný `zzzzzzzzzzzzzzzz-tipsport-optimization.conf` z `surebet-server-inspector.service.d`, `systemctl daemon-reload`, reštartovať iba Inspector pri aktívnom guarde a obnoviť predchádzajúce parametre hľadania, ak bežalo. Záloha jednotky `/root/backup-tipsport-inspector-mcBCwwJ8`. Starou SQLite snímkou **neprepisovať** medzičasom prijaté návrhy či rozhodnutia operátora.

**Následná výmena iba Inspectora, 8. 12. po polnoci:** `ea0db46c2dfe3e02796d5945181a571e70bff9af` na základe `5adefd9`. Ak dvaja súperi alebo nejasné poradie strán vylúčia zápas z výpočtu, priame alternatívy zostanú na ručné posúdenie; neurčená orientácia nemá vymyslené skóre. Odlišná množina alternatív vytvorí samostatný návrh, nemení rozhodnutie o staršom. Pri prekročení limitu porovnaní sa neúplná množina nevydáva za úplnú. Návrat tejto výmeny na `5adefd9`: overiť účinnú revíziu, odstrániť **iba** `/etc/systemd/system/surebet-server-inspector.service.d/zzzzzzzzzzzzzzzzz-tipsport-review-collisions.conf`, `systemctl daemon-reload`, reštartovať iba Inspector pri aktívnom guarde a obnoviť dovtedy aktívne hľadanie s rovnakými parametrami. Záloha jednotky `/root/backup-tipsport-inspector-ehVRqWNd`; snímka fronty `/root/tipsport-readers-M1U79eqm/queue.before.sqlite3` slúži na porovnanie, nie na prepis živej databázy.

Prevádzkové signály: v `automat.log` riadky `Tipsport: relácia pripravená…`, `relácia vypršala (401 SESSION_DOES_NOT_EXIST) – otváram novú`, každých 30 s počty zoznamov/pohľadov/detailov; v `tipsport-state.json` `rate_limits` (časy 429 za poslednú hodinu), `adaptive_rate.limit` (naučený strop), `last_denial`, `last_session_expired`. Zákaz zdroja (dokument `/kurzy` s 401/403/407/429/výzvou, 3. aplikačný 429 za hodinu, iný 429, 403, výzva v REST) uvoľní iba operátor príkazom `surebetctl resume tipsport` po zistení príčiny.

**Návrat vydania `2afa641`** (nevykonávať cez novšiu koordinovanú výmenu): porovnať aktuálne drop-iny a revízie so zálohou `/root/backup-ws2-market-confirm-20261207-204436/`. Zo štyroch dotknutých jednotiek odstrániť **iba** vlastný `zzzzzzzzzzzzzz-market-confirm.conf`. Bráne vrátiť zálohovaný `zzzzzzzzz-tipsport-coalesce.conf` (viazanie `5b0c8dd` aj pre import z `035327a`). Po `systemctl daemon-reload` obnoviť najskôr bránu so zlučovaním a automat `d2cc869`, až potom po jednom čitateľov. Zachovať všetky medzičasom schválené nezávislé opravy. Overiť skutočné `PYTHONPATH`/`cwd`, príjem v Scanneri a Inspectore a obnoviť hľadanie arbitráží iba ak pred návratom bežalo. Nikdy nekopírovať starý `sites.json`, centrálnu konfiguráciu ani `tipsport-state.json` cez aktuálny stav. Návrat nemá meniť zákaz ani generáciu žiadnej stávkovky.

**Incident 6.–7. 12. 2026 – preťaženie brány a oprava.** Brána (`surebet-server-gateway`, jeden Python proces aj pre Niké, Stake a SYNOTtip) rástla s počtom trhov Tipsportu z 7 % jadra pred nasadením na 100 % pri ~45 tis. trhoch (00:03). Profil (`py-spy`): 48 % prestavba zápasu v `CaptureSource._export_fixture`/`mapping`, 30 % JSON výstup pre Scanner a Inspector. Príčina: každé potvrdenie trhu menilo token celého zápasu (per-market `confirmed_at` je súčasťou `Fixture`), takže `BatchBuilder` posielal celý zápas ~4× za minútu. Pri saturácii vypršal plán automatu (`/api/ingest-wanted`), automat 23:59:05 zatvoril karty Tipsportu, Niké a Stake; Stake potom nemohol otvoriť kartu pod tou istou generáciou. Postup: 00:19 Tipsport dočasne vypnutý v bráne; 00:32:29 nasadená oprava `5b0c8dd` (samotné potvrdenie zápasu ide von najviac raz za 60 s, zmeny a detaily hneď, potvrdenie po medzere ≥ 210 s hneď – pozri `cdp_source.py` `_CONFIRM_COALESCE_SEC`) a reštart iba brány; 00:33:48 Tipsport znova zapnutý; 05:24 obnovená generácia Stake (`sites disable/enable stake` nástrojom produkčného vydania brány) a pôvodná hodnota `generations.synottip = 1`, ktorú prepísal `surebetctl` (spúšťa `cdp_gateway sites` z vydania `b15871d`, ktoré pole `generations` v `sites.json` nepozná a zahodí ho). Po oprave: CPU brány 22–35 % jadra pri 55 tis. trhoch, Tipsport v jednej relácii od 00:33:48 bez prerušenia, Stake od 05:24:13 zbiera.

Prvú opravu `5b0c8dd` nahradilo v `2afa641` potvrdenie jednotlivého trhu v spoločnom kontrakte (`mc=1`). Samotný posun času ide pri najbližšom zbere dávky; cena, dostupnosť a zmena množiny trhov/výberov idú celým zápasom. Čas trhu je minimum z časov jeho vlastných buniek. Zmeny pomocných údajov v hlavičke môžu počkať 60 s. Diagnostické `extra` u čitateľa pochádza z posledného prenosu obsahu; nepoužíva sa ako dôkaz posledného kanála ani individuálneho potvrdenia.

`surebetctl`: oprava `df4ed90` zachovala generácie, ale pri oddelenom Pythone a `PYTHONPATH` vybrala starý zapisovač z venv. Od 7. 12. 22:02 je nainštalovaný `70e3848450543d8b42140c30f333d0a403a1ee1c`. Berie interpreter a modul osobitne z bežiaceho procesu; pri inom pripojenom zapisovači alebo nekompatibilnej schéme zápis odmietne. `SiteStates` upravuje pôvodný dokument pod `sites.lock` a nahrádza ho atómovo. Záloha odkazu pred touto výmenou: `/root/backup-surebetctl-split-zliXPFT3/surebetctl.link`. Návrat samotného odkazu nevyžaduje reštart; so starým odkazom nepoužívať mutácie. Pri návrate nikdy neobnovovať starú kópiu produkčného `sites.json`.

## Prvý detail po reštarte

Gateway si v `tipsport-structure.json` pri `sites.json` pamätá, ktoré zápasy mali v plnom detaile použiteľné trhy. Súbor je viazaný na generáciu zdroja, schému a verziu klasifikátora; najviac 1 200 zápasov a 1 MiB. Prvé nasadenie začína bez súboru. Poškodený alebo nečitateľný súbor nesmie zablokovať príjem.

Šiesty prvok `scheduling.tipsport.rows[matchId]` je počet známych trhov čakajúcich na detail. Slúži výlučne na poradie požiadaviek. Do OddsStore z neho neprejde cena, dostupnosť, klasifikácia ani potvrdenie. Rovnaké `eventId` a `oppId` nevylučujú zmenu periódy či vyhodnotenia. Na návrat detailovej klasifikácie treba nový detail; opakovanie detailu len kvôli bunkám obnoviteľným pohľadom nemá jeho prioritu. Rozpočet, rezerva pozadia a pravidlá presnej revalidácie sa nemenia.

Ak Gateway nedáva silnejší signál a na rade je rezervovaný prvý detail, zberač preferuje zápas s vyšším natívnym `countEventTables`. Splatný kurz obnoviteľný pohľadom nie je dôvod minúť tento slot. V okne 20 detailov s aspoň štyrmi prvými čítaniami dostane pri ďalšom rezervovanom výbere prednosť najdlhšie čakajúci známy zápas, ak také čítanie v okne ešte nebolo. Počet tabuliek nehovorí nič o použiteľnosti ani o vyhodnotení trhu.

Pri najmenej 20 neprečítaných splatných zápasoch so známym kladným počtom tabuliek môže plánovač venovať prvému čítaniu až 80 % detailov. Podiel klesá s radom; pri vyššej overenej priorite ostáva základná rezerva.

Po reštarte automatu zápas nečerpá rezervu na prvé čítanie, ak čerstvý plán Gateway uvádza `identity: "ok"` a `detail_since_restart: true`. Stále sa môže dostať na rad ako bežný detail. Samotné čerstvé kurzy z pohľadu (`ek`, `exp`) čítanie detailu nedokazujú.

`ops.detail.{never_picks,repeat_picks,gap_picks,view_covered_repeats}` meria výber práce, nie úspech na zdroji. Účinok overuj oproti rovnakým pôvodným kľúčom a podľa vlastných potvrdení trhov; samotný počet obnovených záznamov na disku nie je pokrytie.

## Známe obmedzenia

Presné okno ani kľúč aplikačného limitu nie sú známe. Jeden zberač rešpektuje pauzu aj naučený strop; `desired_max_rps: 10` nie je cieľová prevádzková rýchlosť. Pri necelom jednom dopyte za sekundu detailný zber celej ponuky nedokáže dodržať vek 300 s. Neaktuálny trh sa uchováva ako natívny dôkaz, nie ako akčná cena. Identita bez nezávislého dôkazu zostáva diagnostická aj po úspešnej revalidácii ceny. Natívny klient s cookies (B), proxy (E), LIVE a automatické stávkovanie nie sú súčasťou tejto cesty.

Blokujúce kritériá spoločného integračného kandidáta (nie ďalšie implementácie v adaptéri):

| Vlastník | Kritérium pred povolením zdroja |
|---|---|
| Gateway C4 / `ingestion.refresh` | ACK nie je dôkaz pre iný cieľ. Dve súbežné žiadosti o rôzne výbery jedného trhu zdieľajú prácu, nie verdikt. Pre každý cieľ Gateway pred lehotou overí priamo v prijatom stave identitu, zdroj, otvorenosť, cenu a pri `force_fresh` nové pozorovanie. |
| Scanner / Inspector | Po neúspešnom povinnom overení nič neposlať ani nezobraziť ako akčné. Po úspechu znovu prepočítať príležitosť s aktualizovanými nohami. Starší verdikt nesmie nahradiť novší. |
| Review Queue / konfigurácia | Pri zlúčení so SYNOTtip zachovať `package.market_review` aj v skrátenom statuse, vyžadovať skutočný boolean pre aktiváciu a poverenia proxy viazať iba na jej výzvu. Neplatný explicitný súbor nesmie zmeniť trasu na priamu. |
