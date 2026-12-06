# Tipsport SK – integrácia

`TipsportSK`, rodina `Tipsport`. Táto vetva mení PREMATCH zdroj `prematch-cdp`. Jednotkou dôkazu nie je úspešný HTTP request, ale konkrétny ponúknutý výber. Predvolená konfigurácia **nezapína zber**. Výsledky nad archívmi a hranice overenia sú vo [VERIFICATION.md](VERIFICATION.md).

## Čo adaptér zbiera

PREMATCH z ponuky a detailov Tipsport SK vrátane neklasifikovaných športov, trhov a výberov. Výnimka: SRL/simulované zápasy. Bez limitu na Mirových osem športov či sedem dní; neznámy celkový počet nie je úplné pokrytie. Chance ani Tipsport CZ nie sú náhradným zdrojom cien.

Samostatný `live` z receivera používa LE/LMEG a verzie JSON Patch. Pasívne predzápasové snímky receivera nemajú potvrdenú kontinuitu, preto nie sú použiteľnými kurzmi. Ich pravidlá sa nemenia; pozri [protokol LIVE](../../../docs/tipsport-live-feed.md).

## Objavovanie zápasov a trhov

`POST /rest/offer/v2/offer` slúži na objavenie natívnych športov, súťaží, zápasov a dostupných pohľadov. Pokračovanie, odmietnutie, opakovaná alebo nečitateľná strana nie sú potvrdením úplného katalógu. `POST /rest/offer/v3/offer` žiada jeden `matchView` pre viac športov. Je to výrez ponuky, nie inventár zápasu. `GET /rest/offer/v3/matches/{matchId}?fromResults=false` nesie tabuľky, boxy a výbery jedného zápasu.

## Transport a protokoly

Izolovaná neprihlásená karta je existujúci transport pre výslovne povolenú trasu. Nepoužívame natívny Python klient: nemáme dôkaz rovnocenného podporovaného prístupu. Neprenášame cookies medzi klientmi, neprepíname trasu po zákaze. JS odovzdáva Gateway surové telo a metadáta požiadavky (`tipsport-cdp-upload/1`). Bežný upload ide cez dávkovú frontu; pri aktívnej kontrole zberač potrebuje potvrdenie prijatia konkrétnej položky, nie len zaradenie do fronty. Scanner aj Inspector dostávajú ten istý `surebet-odds/1` kontrakt.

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

Pri odmietnutí aplikačného HTTP dopytu zapisuje hotfix do `tipsport-state.json` iba `last_denial`: čas prijatia (Unix s), operáciu, metódu, cestu bez query, status a spracované `retry_after_sec` (`null`, ak hlavička chýba). Ide o posledný pozorovaný incident, nie kontrolu dostupnosti. Staré záznamy sa nedopočítavajú. Navigačná blokácia a zákaz v Gateway sú samostatné dôkazy; nevypovedajú o pôvode upstream odpovede.

Pred vytvorením karty hotfix vyžaduje `SUREBET_PROXIES_FILE` s vlastnou položkou `bookmakers.tipsport`. Výslovný priamy režim vyžaduje súčasne `enabled: false` a `mode: "direct"`; samotné vypnutie proxy, chýbajúci súbor ani chybná konfigurácia priamy režim nepovolia. Chrome vytvorí samostatný kontext s `direct://`; ak kontext nevznikne, nepoužije sa bežná karta. Uložený host, port ani referencia na tajomstvo sa pri výbere priamej trasy nepoužijú. Pri autentifikovanej proxy tento adaptér naďalej skončí pred navigáciou. `TIPSPORT_PROXY_URL=<PROXY_URL>` je formát odovzdania do chráneného úložiska, nie premenná automaticky načítavaná prehliadačom. Výber trasy nemení povolenie zberu, rozpočet ani spracovanie odmietnutí.

## Známe obmedzenia

Chýba archivované skutočné telo `v3/offer` porovnateľné s detailom rovnakého zápasu a intervalom. Neznáma je wire efektivita, úplnosť živého katalógu aj udržateľné tempo. Nezbierajú sa kurzy z inej značky, neautomatizuje sa tiket ani nenasadzuje alternatívny transport po odmietnutí. Pred koordinovaným nasadením treba overiť presný verdikt za každý súbežný cieľ v spoločnom C4 a zablokovať publikáciu po neúspešnom povinnom overení. Nič z tejto vetvy nemá byť samostatne aktivované.

Blokujúce kritériá spoločného integračného kandidáta (nie ďalšie implementácie v adaptéri):

| Vlastník | Kritérium pred povolením zdroja |
|---|---|
| Gateway C4 / `ingestion.refresh` | ACK nie je dôkaz pre iný cieľ. Dve súbežné žiadosti o rôzne výbery jedného trhu zdieľajú prácu, nie verdikt. Pre každý cieľ Gateway pred lehotou overí priamo v prijatom stave identitu, zdroj, otvorenosť, cenu a pri `force_fresh` nové pozorovanie. |
| Scanner / Inspector | Po neúspešnom povinnom overení nič neposlať ani nezobraziť ako akčné. Po úspechu znovu prepočítať príležitosť s aktualizovanými nohami. Starší verdikt nesmie nahradiť novší. |
| Review Queue / konfigurácia | Pri zlúčení so SYNOTtip zachovať `package.market_review` aj v skrátenom statuse, vyžadovať skutočný boolean pre aktiváciu a poverenia proxy viazať iba na jej výzvu. Neplatný explicitný súbor nesmie zmeniť trasu na priamu. |
