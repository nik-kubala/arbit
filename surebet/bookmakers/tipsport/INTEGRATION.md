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

**Aplikačný limit tempa.** 429 s kódom `API_RATE_LIMIT_REACHED` (Tipsport posiela `Retry-After: 0`) znamená pauzu najmenej 60 s a naučený strop `AdaptiveRate` na 90 % tempa pri limite (`learned_limit_rps`, uvoľnenie +5 % za 2 h bez limitu, prežije reštart; do 7. 12. 2026 to bolo 80 %). Súbežná odpoveď toho istého nárazu sa nepočíta druhýkrát. Tretí taký limit v kĺzavej hodine (`rate_limits` v `tipsport-state.json`) a akýkoľvek iný 429 vedú k bežnému zákazu cez bránu. Merané hranice: 0,6 req/s (36/min) 15 min bez limitu, 1,0 req/s (60/min) limit po ~205 s; v prevádzke 7. 12. limit pri 0,76 req/s (po 61 s) a pri 0,704 req/s (~6 min po novej relácii, predtým 0,704 ~3 h bez limitu), 0,661–0,671 req/s bez limitu. Presné okno limitu Tipsport nezverejňuje; faktor 0,8 by po každom limite držal tempo ~9 h pod overenou čistou úrovňou, 0,9 osciluje približne medzi 0,63 a 0,73 req/s.

## Úvodný stav a priebežné aktualizácie

Discovery a plný detail sú úplná zberová vrstva; filtrovaný pohľad je aditívna rýchla vrstva. Nenájdený výber v pohľade sa nemaže. Čas štartu požiadavky určuje poradie pretekajúcich odpovedí; čas prijatia platí iba pre explicitne doručené údaje. PREMATCH kandidát má TTL 300 s, nie automatické 300-sekundové povolenie na publikáciu.

## Prečo táto stratégia

Prevádzkové meranie referencie potvrdzuje, že jeden pohľad môže obslúžiť viac zápasov. Nepotvrdzuje, že lacnejšie nahradí každý detail, ani úplnosť výsledku pre všetky požadované športy. Preto má detail vlastnú kapacitu aj po získaní cien cez pohľad. Dve hráčske rodiny s opakovaným nulovým počtom mapovaných riadkov nie sú dôkaz neexistencie týchto trhov. Na diagnostiku patrí surová odpoveď a dôvod odmietnutia, nie zvyšovanie tempa.

## Znovupoužité spoločné komponenty

`AdaptiveRate` pre všetky operácie, spoločný plán Gateway pre priority, existujúca požiadavka C4 s lehotou pre aktívne overenie, `BatchBuilder`, `OddsStore`, wire, výpočet arbitráže, Review Queue a settlement brána. Tipsport vlastní iba pôvod a identitu buniek, voľbu pohľadu/detailu a preklad odpovede. Nepáruje si zápasy s ostatnými stávkovkami sám.

## Mapovanie na kontrakt

Natívna identita je `(matchId, eventId, oppId)`; `oppNumber` je označenie výsledku, nie identifikátor. Natívny typ, pohľad, tabuľka, box a jeho podmienky sa nesmú zamieňať za dobu hry alebo settlement. Zachovávajú sa natívne ceny aj pri pozastavení; neprístupný alebo neidentifikovateľný výber nesmie overiť tip. Dôkaz významu je v `mapping.py` a v archivovaných vstupoch, nie v samotnom názve pohľadu. Nejasný rozsah, účastník, jednotka či push znamená bez výpočtu; spoločná kontrola nevydá neoverené pravidlá za kompatibilné.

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

Nasadené 6. 12. 2026 22:24:13 CET: release `/opt/surebet-server/releases/8ecae66bd10d335d0f068777507836e94c216bcf`, drop-in `/etc/systemd/system/surebet-server-automat@prematch.service.d/zzzzzzzzzzzz-tipsport-session.conf` (iba `WorkingDirectory=<release>/tools/bet365-cdp`), v `/etc/surebet-server/wave2b-bookmakers.json` pre `tipsport` `initial_rps: 0.5` a `workers: 1`. Reštartoval sa iba spoločný `surebet-server-automat@prematch` (zbiera aj Niké, SYNOTtip a Stake; obnovia sa samy podľa plánu, Niké po vlastnej 5-min pauze AdaptiveRate); guard, brána, `browser@prematch`, Scanner, Inspector, Fortuna a Tipos sa nereštartovali. Po štarte jediné `surebetctl resume tipsport` zrušilo starý stav `auth_required` z 12:06. Záloha: `/root/backup-tipsport-session-20261206-222412/` (`wave2b-bookmakers.json`, `tipsport-state.json`, `sites.json`, kópia adresára drop-inov, PID pred nasadením).

Prevádzkové signály: v `automat.log` riadky `Tipsport: relácia pripravená…`, `relácia vypršala (401 SESSION_DOES_NOT_EXIST) – otváram novú`, každých 30 s počty zoznamov/pohľadov/detailov; v `tipsport-state.json` `rate_limits` (časy 429 za poslednú hodinu), `adaptive_rate.limit` (naučený strop), `last_denial`, `last_session_expired`. Zákaz zdroja (dokument `/kurzy` s 401/403/407/429/výzvou, 3. aplikačný 429 za hodinu, iný 429, 403, výzva v REST) uvoľní iba operátor príkazom `surebetctl resume tipsport` po zistení príčiny.

Návrat (rollback): `rm /etc/systemd/system/surebet-server-automat@prematch.service.d/zzzzzzzzzzzz-tipsport-session.conf && cp -a /root/backup-tipsport-session-20261206-222412/wave2b-bookmakers.json /etc/surebet-server/ && systemctl daemon-reload && systemctl restart surebet-server-automat@prematch` – automat sa vráti na `b3aee4bcb504` (natívny anonymný transport, ktorý dostane 401). Ak má Tipsport ostať vypnutý, pred reštartom nastaviť v centrálnom súbore `tipsport.enabled: false`. Naučený stav `tipsport-state.json` sa pri návrate nemaže.

**Incident 6.–7. 12. 2026 – preťaženie brány a oprava.** Brána (`surebet-server-gateway`, jeden Python proces aj pre Niké, Stake a SYNOTtip) rástla s počtom trhov Tipsportu z 7 % jadra pred nasadením na 100 % pri ~45 tis. trhoch (00:03). Profil (`py-spy`): 48 % prestavba zápasu v `CaptureSource._export_fixture`/`mapping`, 30 % JSON výstup pre Scanner a Inspector. Príčina: každé potvrdenie trhu menilo token celého zápasu (per-market `confirmed_at` je súčasťou `Fixture`), takže `BatchBuilder` posielal celý zápas ~4× za minútu. Pri saturácii vypršal plán automatu (`/api/ingest-wanted`), automat 23:59:05 zatvoril karty Tipsportu, Niké a Stake; Stake potom nemohol otvoriť kartu pod tou istou generáciou. Postup: 00:19 Tipsport dočasne vypnutý v bráne; 00:32:29 nasadená oprava `5b0c8dd` (samotné potvrdenie zápasu ide von najviac raz za 60 s, zmeny a detaily hneď, potvrdenie po medzere ≥ 210 s hneď – pozri `cdp_source.py` `_CONFIRM_COALESCE_SEC`) a reštart iba brány; 00:33:48 Tipsport znova zapnutý; 05:24 obnovená generácia Stake (`sites disable/enable stake` nástrojom produkčného vydania brány) a pôvodná hodnota `generations.synottip = 1`, ktorú prepísal `surebetctl` (spúšťa `cdp_gateway sites` z vydania `b15871d`, ktoré pole `generations` v `sites.json` nepozná a zahodí ho). Po oprave: CPU brány 22–35 % jadra pri 55 tis. trhoch, Tipsport v jednej relácii od 00:33:48 bez prerušenia, Stake od 05:24:13 zbiera.

Nasadenie opravy brány: `cdp_source.py` z commitu `5b0c8dd04e0e55af4cdf5e766b686544065f884e` je v `/opt/surebet-server/diagnostics/5b0c8dd04e0e55af4cdf5e766b686544065f884e/cdp_source.py` a drop-in `/etc/systemd/system/surebet-server-gateway.service.d/zzzzzzzzz-tipsport-coalesce.conf` ho cez `BindReadOnlyPaths` prekrýva v release brány `290a769` (rovnaký vzor ako existujúci drop-in diagnostiky SYNOTtipu). Oproti `290a769` sa súbor líši len touto zmenou. Záloha: `/root/backup-tipsport-gw-20261207-003228/` (drop-iny brány, `sites.json` pred jednotlivými zásahmi, PID). Návrat opravy brány: `rm /etc/systemd/system/surebet-server-gateway.service.d/zzzzzzzzz-tipsport-coalesce.conf && systemctl daemon-reload && systemctl restart surebet-server-gateway` – iba spolu s vypnutím Tipsportu (`cdp_gateway sites disable tipsport`), inak sa preťaženie vráti. Reštart brány preruší export všetkých zdrojov brány na niekoľko sekúnd; ak automat medzitým stratí plán, Stake potrebuje nové zvýšenie generácie (`sites disable stake` a `sites enable stake` cez Python produkčného vydania brány z adresára `/var/lib/surebet-server/gateway`, nie cez `surebetctl`).

## Známe obmedzenia

Neznáma je presná definícia aplikačného limitu Tipsportu (okno, kľúč: IP či relácia); zberač preto beží na jednej relácii a učí sa strop z doložených 429 (v produkcii 7. 12.: limit pri 0,76 req/s, naučený strop 0,61–0,64 req/s). Pri tomto tempe sa detail jedného zápasu obnoví zhruba raz za hodinu, takže trhy dostupné iba z detailu väčšinou expirujú (78 % trhov exportu je starších ako 300 s); trhy z pohľadov v3 sú čerstvé (94 % do 300 s). Samotné potvrdenie zápasu ide z brány najviac raz za 60 s; akčná publikácia (≤ 30 s) preto stojí na revalidácii detailom. Záťaž brány rastie s počtom exportovaných trhov (vrátane expirovaných a uzavretých zápasov do 24 h po štarte) – trvalé riešenie je spoločný per-market delta kontrakt v Shared Core. Nezbierajú sa kurzy z inej značky, neautomatizuje sa tiket ani sa nenasadzuje alternatívny transport po odmietnutí. Natívny prístup s cookies z prehliadača (B) a proxy trasa (E) nie sú v kóde aktívne.

Blokujúce kritériá spoločného integračného kandidáta (nie ďalšie implementácie v adaptéri):

| Vlastník | Kritérium pred povolením zdroja |
|---|---|
| Gateway C4 / `ingestion.refresh` | ACK nie je dôkaz pre iný cieľ. Dve súbežné žiadosti o rôzne výbery jedného trhu zdieľajú prácu, nie verdikt. Pre každý cieľ Gateway pred lehotou overí priamo v prijatom stave identitu, zdroj, otvorenosť, cenu a pri `force_fresh` nové pozorovanie. |
| Scanner / Inspector | Po neúspešnom povinnom overení nič neposlať ani nezobraziť ako akčné. Po úspechu znovu prepočítať príležitosť s aktualizovanými nohami. Starší verdikt nesmie nahradiť novší. |
| Review Queue / konfigurácia | Pri zlúčení so SYNOTtip zachovať `package.market_review` aj v skrátenom statuse, vyžadovať skutočný boolean pre aktiváciu a poverenia proxy viazať iba na jej výzvu. Neplatný explicitný súbor nesmie zmeniť trasu na priamu. |
