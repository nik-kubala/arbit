# Tipsport SK – integrácia

`TipsportSK`, rodina `Tipsport`. Táto vetva mení PREMATCH zdroj `prematch-cdp`. Jednotkou dôkazu nie je úspešný HTTP request, ale konkrétny ponúknutý výber. Predvolená konfigurácia **nezapína zber**. Výsledky nad archívmi a hranice overenia sú vo [VERIFICATION.md](VERIFICATION.md).

## Čo adaptér zbiera

PREMATCH z ponuky a detailov Tipsport SK vrátane neklasifikovaných športov, trhov a výberov. Výnimka: SRL/simulované zápasy. Bez limitu na Mirových osem športov či sedem dní; neznámy celkový počet nie je úplné pokrytie. Chance ani Tipsport CZ nie sú náhradným zdrojom cien.

Samostatný `live` z receivera používa LE/LMEG a verzie JSON Patch. Pasívne predzápasové snímky receivera nemajú potvrdenú kontinuitu, preto nie sú použiteľnými kurzmi. Ich pravidlá sa nemenia; pozri [protokol LIVE](../../../docs/tipsport-live-feed.md).

## Objavovanie zápasov a trhov

`POST /rest/offer/v2/offer` slúži na objavenie natívnych športov, súťaží, zápasov a dostupných pohľadov. Pokračovanie, odmietnutie, opakovaná alebo nečitateľná strana nie sú potvrdením úplného katalógu. `POST /rest/offer/v3/offer` žiada jeden `matchView` pre viac športov. Je to výrez ponuky, nie inventár zápasu. `GET /rest/offer/v3/matches/{matchId}?fromResults=false` nesie tabuľky, boxy a výbery jedného zápasu.

## Transport a protokoly

Produkčný transport je **natívny anonymný identifikovaný HTTP klient** (`tools/bet365-cdp/tipsport-native.mjs`, `node:https.request`) vo vnútri toho istého TipsportCollector, plánovača, rozpočtu a Gateway uploadu – žiadny paralelný scanner. To opisuje softvér, nie potvrdenie prístupu od Tipsportu. Automatizovaný prehliadač proti tipsport.sk sa nepoužíva (pravidlo repozitára; stránková cesta `fetchExpression` ostáva pre offline testy). Legacy klient `surebet/providers/tipsport.py` ostáva zakázaný mimo rozpočtu aj brány. Neprenášame cookies medzi klientmi, neprepíname trasu po zákaze. JS odovzdáva Gateway surové telo a metadáta požiadavky (`tipsport-cdp-upload/1`). Bežný upload ide cez dávkovú frontu; pri aktívnej kontrole zberač potrebuje potvrdenie prijatia konkrétnej položky, nie len zaradenie do fronty. Scanner aj Inspector dostávajú ten istý `surebet-odds/1` kontrakt.

## Úvodný stav a priebežné aktualizácie

Discovery a plný detail sú úplná zberová vrstva; filtrovaný pohľad je aditívna rýchla vrstva. Nenájdený výber v pohľade sa nemaže. Čas štartu požiadavky určuje poradie pretekajúcich odpovedí; čas prijatia platí iba pre explicitne doručené údaje. PREMATCH kandidát má TTL 300 s, nie automatické 300-sekundové povolenie na publikáciu.

## Prečo táto stratégia

Prevádzkové meranie referencie potvrdzuje, že jeden pohľad môže obslúžiť viac zápasov. Nepotvrdzuje, že lacnejšie nahradí každý detail, ani úplnosť výsledku pre všetky požadované športy. Preto má detail vlastnú kapacitu aj po získaní cien cez pohľad. Dve hráčske rodiny s opakovaným nulovým počtom mapovaných riadkov nie sú dôkaz neexistencie týchto trhov. Na diagnostiku patrí surová odpoveď a dôvod odmietnutia, nie zvyšovanie tempa.

## Znovupoužité spoločné komponenty

`AdaptiveRate` pre všetky operácie, spoločný plán Gateway pre priority, existujúca požiadavka C4 s lehotou pre aktívne overenie, `BatchBuilder`, `OddsStore`, wire, výpočet arbitráže, Review Queue a settlement brána. Tipsport vlastní iba pôvod a identitu buniek, voľbu pohľadu/detailu a preklad odpovede. Nepáruje si zápasy s ostatnými stávkovkami sám.

## Mapovanie na kontrakt

Natívna identita je `(matchId, eventId, oppId)`; `oppNumber` je označenie výsledku, nie identifikátor. Natívny typ, pohľad, tabuľka, box a jeho podmienky sa nesmú zamieňať za dobu hry alebo settlement. Zachovávajú sa natívne ceny aj pri pozastavení; neprístupný alebo neidentifikovateľný výber nesmie overiť tip. Dôkaz významu je v `mapping.py` a v archivovaných vstupoch, nie v samotnom názve pohľadu. Nejasný rozsah, účastník, jednotka či push znamená bez výpočtu; spoločná kontrola nevydá neoverené pravidlá za kompatibilné.

## Konfigurácia, spustenie, testy

`bookmakers.offline.json` je vypnutý príklad: desired 10 req/s, počiatočné tempo 0,5 req/s, jeden worker. Technický strop ani súhlas operátora nie sú doloženým povolením Tipsportu. Nepripájať v produkcii pred schválením celej trasy, účinného limitu a integrovaného publikačného kontraktu. Všetky nasledujúce príkazy sú offline:

```sh
python -m surebet.bookmakers.tipsport.tests_replay
python -m surebet.bookmakers.tipsport.replay_eval surebet/bookmakers/tipsport/fixtures/replay
python -m surebet.bookmakers.tipsport.tests_gateway_wave
node tools/bet365-cdp/test-tipsport.mjs
```

## Ladenie

Rozlišovať nedoručenie, neplatnú štruktúru, pozastavenie, prázdny pohľad a platné cenové pozorovanie. `python -m surebet.ingestion evidence tipsport` opisuje obsah nahraných vstupov – nie aktívnu ponuku stávkovky. CDP interne prenesené a dekódované bajty nie sú meradlom úspor upstream prevádzky.

Pri odmietnutí zapisuje zberač do `tipsport-state.json` iba `last_denial`: čas prijatia (Unix s), operáciu, metódu, cestu bez query, status a `retry_after_sec`. Pri `status: challenge` nové záznamy rozlišujú explicitnú hlavičku (`signal: cf_mitigated`) od HTML namiesto očakávaného JSON (`signal: html_instead_of_json`) a uchovávajú číselný `http_status`. V oboch prípadoch ostáva STOP. Neukladá sa telo, hlavičky relácie ani cookie. Starý záznam bez `signal` tieto príčiny nerozlíši; jeho `retry_after_sec: null` pri HTML nedokazuje neprítomnosť hlavičky. Nové záznamy ju zohľadnia aj pri HTTP 200 s HTML. Zákaz v Gateway nie je ďalšia nezávislá vzorka odpovede.

**Produkcia, 6. 12. 2026 11:27 CET.** Na `proxmox2` je `e5ae480441744b9c7f50f829abd0a1398648e024` nainštalovaný a vybraný pre najbližší štart `automat@prematch` (`zzzzzzzzz-tipsport-diagnostics.conf`, mení iba `WorkingDirectory`). Natívny test tejto revízie prešiel pod účtom služby v sieťovom priestore iba s loopbackom. Spoločný proces PID 2364133 stále používal `4c11e164d8ce`; kvôli vypnutému Tipsportu nebol prerušený zber Niké, SYNOTtipu ani Stake. PID všetkých ôsmich kontrolovaných jednotiek vrátane guardu sa pri nasadení nezmenil. Návrat pred reštartom: odstrániť iba tento drop-in a znovu načítať definície jednotiek, nie zasahovať do stavu zdrojov.

Centrálny plán: Tipsport povolený, strop 10 req/s, priama trasa, proxy vypnutá. Gateway: `challenge`, prijaté dávky 0; Scanner: 0 zápasov, 0 mapovaných trhov, 0 kurzov; Inspector: bez riadka `TipsportSK/prematch`. Posledný incident je stále pôvodný `POST /rest/offer/v2/offer` o 10:25:56.609 CET; presný HTTP kód ani typ odpovede sa spätne nedajú určiť. Pri nasadení neprebehla žiadna požiadavka na Tipsport. Súvislý zber nezačal, preto nie je 15-minútové okno tempa, spotreby ani čerstvosti Tipsportu. Pred obnovou je potrebné potvrdenie poskytovateľa pre konkrétny automatizovaný produkčný prístup; čas, centrálne `enabled` ani otvorená stránka nie sú potvrdením.

**Produkcia, 6. 12. 2026 12:06:39.763 CET.** Po uplynutí uloženej pauzy a po operátorskom potvrdení súhlasu poskytovateľa sa vykonalo jediné `surebetctl resume tipsport`. Bežiaci `e5ae480` poslal rovnaký discovery POST priamo, bez novej relácie a bez proxy. Výsledok: **HTTP 401**, bez `Retry-After`, nie neurčité `challenge`. O 12:06:39.766 Gateway znovu zastavila iba Tipsport (`auth_required`). Pôvodný aj nový záznam sú zachované; prvý je v `/root/surebet-tipsport-authorized-direct-gkyuj0wv/pre-resume.json`. Telemetria: jedna požiadavka, následne 0 req/s, regulátor 0,42/s, hard 10/s, žiadna prijatá dávka, žiadny trh v Scanneri ani v Inspectore. Služby sa nereštartovali.

Lokálna referencia Mirovho zberača robí rovnaký discovery POST a JSON, ale až po načítaní `/kurzy`, vo vlastnom profile a v kontexte stránky. Prehliadač spravuje reláciu a pravidlá pôvodu; priamy klient reláciu neprenáša. HTTP 401 dokladá odmietnutie anonymnej produkčnej požiadavky, nie požadovanú autentifikačnú schému či konkrétnu chýbajúcu cookie. Po 401 sa neskúšal iný profil, prenos relácie ani proxy. Na pokračovanie treba od poskytovateľa technický postup pre tento endpoint, nie ďalšie všeobecné potvrdenie objemu. Typ tela produkčnej odpovede táto revízia neuložila; novší kód uchováva na natívnej trase aj číselný status a typ MIME bez parametrov, nie celé hlavičky ani telo.

Pri ďalšom odmietnutí zapíše natívny zberač do `last_denial` aj začiatok a koniec požiadavky a, ak ho server poslal, syntakticky overený identifikátor `cf_ray`. Slúžia poskytovateľovi na dohľadanie konkrétnej odpovede. Neprítomné identifikátory sa nedomýšľajú; staršie incidenty sa spätne nemenia. Neukladajú sa cookies, celé hlavičky, parametre URL ani telo odpovede.

**16:32 CET – diagnostika aktívna.** `automat@prematch` načítal `b3aee4bcb504` (zahŕňa `b572e8e`), PID 2945859; guard, ďalších šesť sledovaných služieb a zákaz `auth_required` ostali pri reštarte nezmenené. Pred reštartom telemetria discovery ukazovala 1 štart, 1 odpoveď, 1 odmietnutie, latenciu 125 ms; v3 aj detail mali 0 štartov. Prenesené bajty na sieti neboli merané. Po reštarte žiadna prijatá dávka, bez 30-minútového okna. Varianty s prenesenou reláciou či inou trasou neboli testované proti odmietajúcemu endpointu.

Presmerovanie REST endpointu (HTTP 3xx, `redirect: 'manual'` vykonané v stránke) sa hlási ako `status: 'redirect'` a spracúva rovnako ako 429: je to dôkaz odmietnutia prístupu, nie sieťová chyba – nie je dôvod opakovať dopyt (precedens Tipos 302 → `offline.etipos.sk`, kde opakované sledovanie presmerovania vracalo údržbovú HTML stránku). Response bez presmerovania, ktorej telo je HTML namiesto JSON, ostáva `challenge`.

Pred vytvorením karty hotfix vyžaduje `SUREBET_PROXIES_FILE` s vlastnou položkou `bookmakers.tipsport`. Výslovný priamy režim vyžaduje súčasne `enabled: false` a `mode: "direct"`; samotné vypnutie proxy, chýbajúci súbor ani chybná konfigurácia priamy režim nepovolia. Uložený host, port ani referencia na tajomstvo sa pri výbere priamej trasy nepoužijú. Priamy režim je **natívny anonymný HTTP transport** (tools/bet365-cdp/tipsport-native.mjs, priamy klient `node:http`/`https.request` – nie fetch/undici, pretože undici maskuje 407 na sieťovú chybu): žiadne cookies, prihlásenie, tokeny ani hlavičky napodobňujúce prehliadač, TLS sa neovplyvňuje, antiblok sa neobchádza, proxy sa nenastavuje, presmerovanie sa nesleduje, žiadna požiadavka sa sama neopakuje; jediná identita je poctivý User-Agent `surebet-tipsport-prematch/1.0`. Žiadny automatizovaný prehliadač proti tipsport.sk sa neotvára (pravidlo repa); legacy stránková cesta `fetchExpression` ostáva len pre offline archívne testy. Transport je zdrojovo viazaný na `/rest/offer/` cesty jediného originu: iná cesta sa odmietne lokálne (`s: -4`), 3xx je fail-closed zamietnutie s nulovým follow-up hopom, 401/403/407/429 sa vracajú presne ako ich server poslal. Dekódované telo (gzip/deflate/br) sa číta so streamingovým limitom `maxLen` – po prekročení sa spojenie zničí a nečítané bajty sa nedočítavajú. Každú natívnu požiadavku tempuje ten istý zdieľaný `AdaptiveRate` zberača (`pace()` je priama povinná brána, wire metering združeného prehliadača tu nevzniká) a spracovanie zamietnutia vrátane `blockedUntil` je spoločné. Natívna voľba nie je reakcia na nové odmietnutie prístupu; pri 401/403/407/429/výzve/presmerovaní ostáva trvalé zamietnutie bránou a obnova len po ľudskom potvrdení. Pri autentifikovanej proxy tento adaptér naďalej skončí pred navigáciou. `TIPSPORT_PROXY_URL=<PROXY_URL>` je formát odovzdania do chráneného úložiska, nie premenná automaticky načítavaná prehliadačom. Výber trasy nemení povolenie zberu, rozpočet ani spracovanie odmietnutí.

## Známe obmedzenia

Chýba archivované skutočné telo `v3/offer` porovnateľné s detailom rovnakého zápasu a intervalom. Neznáma je wire efektivita, úplnosť živého katalógu aj udržateľné tempo. Nezbierajú sa kurzy z inej značky, neautomatizuje sa tiket ani nenasadzuje alternatívny transport po odmietnutí. Pred koordinovaným nasadením treba overiť presný verdikt za každý súbežný cieľ v spoločnom C4 a zablokovať publikáciu po neúspešnom povinnom overení. Nič z tejto vetvy nemá byť samostatne aktivované.

Blokujúce kritériá spoločného integračného kandidáta (nie ďalšie implementácie v adaptéri):

| Vlastník | Kritérium pred povolením zdroja |
|---|---|
| Gateway C4 / `ingestion.refresh` | ACK nie je dôkaz pre iný cieľ. Dve súbežné žiadosti o rôzne výbery jedného trhu zdieľajú prácu, nie verdikt. Pre každý cieľ Gateway pred lehotou overí priamo v prijatom stave identitu, zdroj, otvorenosť, cenu a pri `force_fresh` nové pozorovanie. |
| Scanner / Inspector | Po neúspešnom povinnom overení nič neposlať ani nezobraziť ako akčné. Po úspechu znovu prepočítať príležitosť s aktualizovanými nohami. Starší verdikt nesmie nahradiť novší. |
| Review Queue / konfigurácia | Pri zlúčení so SYNOTtip zachovať `package.market_review` aj v skrátenom statuse, vyžadovať skutočný boolean pre aktiváciu a poverenia proxy viazať iba na jej výzvu. Neplatný explicitný súbor nesmie zmeniť trasu na priamu. |
