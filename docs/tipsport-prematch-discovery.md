# Tipsport.sk PRE-MATCH – objavovanie katalógu a stav dôkazov

Stav k 5. 11. 2026. Implementované je pasívne získavanie REST snímok a dynamického katalógu,
nie potvrdený realtime predzápasový feed ani automatické načítanie celej svetovej ponuky.
Existujúci LIVE scanner používa naďalej iba potvrdený LIVE zdroj.

## Zdroje a hranice overenia

- `assets/tipsport_prematch_fixtures/sports_tree_snapshot.json`: očistená projekcia odpovede
  `GET /rest/offer/v6/sports`, zachytenej 5. 11. 2026 o 12:05:20.339 UTC.
- `matches_top_snapshot.json`, `snapshot_times.json` a `README.md` v rovnakom priečinku:
  pôvod, parametre a rozsah TOP_MATCHES; normalizované JSONL nie je ďalší nezávislý zdroj.
- Používateľovo pozorovanie navigácie: `data-atid="menu||SUPERSPORT||35"` a zoznam 26 športov.
  Toto pozorovanie nie je nové meranie DOM ani dôkaz volania konkrétneho endpointu po kliknutí.
- `surebet/providers/tipsport.py`: historicky implementovaný klient `v2/offer`, zmapovaný podľa
  jeho komentára 3. 11. 2026. Implementácia klienta nie je potvrdenie dnešnej API schémy.
- V pôvodnom HAR `assets/tipsport-premach` boli cielene skontrolované športové REST odpovede
  a zachytené verejné skripty. Obsahuje iba `matches/top` a `v6/sports`; skripty
  `/twister/js/common.js` neobsahujú odkazy na `/rest/offer/` ani uvedené schémy ponuky.
  V tomto prvom zázname chýbala odpoveď stránky športu, súťaže aj detailu zápasu.
- `assets/tipsport_prematch_hadzana_fixtures/`: novší manuálny záznam 13:59:59–14:00:23 UTC
  už obsahuje ponuku hádzanej, dve súťaže a detail Viborg Ž – Esbjerg Ž.
  Športové odpovede potrebné pre testy sú uložené aj pod
  `surebet/tipsport_feed/fixtures/prematch/`, nie ako závislosť od ignorovaného `assets/`.

Analýza bola offline, bez nových požiadaviek na Tipsport. `assets/` zostáva ignorovaný Gitom;
HAR môže obsahovať tajné údaje a nesmie sa commitovať. Dokumentácia na serveri nevyžaduje tieto
lokálne podklady; aplikácia ani testy na nich nezávisia.

## Potvrdená schéma stromu

Odpoveď má koreň `data`; každý pozorovaný uzol obsahuje celočíselné `id`, `type` a pole `children`.
Rodičovský vzťah je daný vnorením, nie poľom `parentId`. Maximálna hĺbka pod koreňom je 4.

| Typ uzla | Počet výskytov | Význam v zachytenom strome |
|---|---:|---|
| `ROOT` | 1 | Koreň, `id=0` |
| `SELECTION` | 1 | „Môj výber“, `id=2`, `/kurzy/moj-vyber` |
| `CATEGORY` | 2 | Prezentačné skupiny „Obľúbené športy“ a „Ostatné športy (A-Z)“ |
| `SUPERSPORT` | 26 | Hlavné športy; 6 v obľúbených a 20 v ostatných |
| `SPORT` | 55 | Podkategórie, napr. muži, ženy, dvojhra či štvorhra |
| `COMPETITION` | 301 | Súťaže, v tejto snímke listy bez detí |

```mermaid
flowchart TD
    R[ROOT] --> SEL[SELECTION]
    R --> CAT[CATEGORY]
    CAT --> SS[SUPERSPORT]
    SS --> SP[SPORT]
    SP --> C[COMPETITION]
```

Každé `(type, id)` je v tejto snímke jedinečné. Holé `id` jedinečné nie je:
`COMPETITION:40` je „1. argentínska liga“, kým `SUPERSPORT:40` je „Stolný tenis“.
Objavovanie preto nesmie používať globálny slovník indexovaný iba číslom.
Budúce opakované výskyty jedného uzla treba vedieť zlúčiť bez straty jeho rodičovských väzieb.

### Polia a väzby

- `SUPERSPORT`: `id`, `title`, `children`, `count`, `url`, `offerIcon`.
- `SPORT`: `id`, `title`, `children`, `count`, `url`, `inMySelection`, `mySelectionId`.
  Záporných ID je 22; sú platnými hodnotami v zachytených dátach, nie indexmi poľa.
- `COMPETITION`: okrem `id`, `title`, `children`, `count`, `url` obsahuje
  `competitionAnnualId`, `superSportId`, `inMySelection`, `mySelectionId`,
  `treeAvailable` a `communityStatsEnabled`.
- `competitionAnnualId` je odlišný identifikátor od `COMPETITION.id`. V tejto snímke sú
  všetky hodnoty prítomné, jedinečné a ani jedna sa nerovná ID príslušnej súťaže.
  Názov naznačuje ročník, jeho životný cyklus však tento jeden záznam nepotvrdzuje.
- Každé `COMPETITION.superSportId` súhlasí s príslušným predkom `SUPERSPORT`.
  Bezprostredný rodič `SPORT` sa musí získať z hierarchie.
- Všetky TOP zápasy sa dajú cez `competitionId` spojiť so stromom. Pri všetkých súhlasia aj
  `competitionAnnualId`, `superSportId` a `sportId` s príslušnými uzlami/predkami.
  Príklad: AC Milan – Ferencvárosi má súťaž `3210`, `competitionAnnualId=265713`,
  `superSportId=16` a predka `SPORT:-1`.

Význam `count`, `treeAvailable` a `mySelectionId` nie je samostatne potvrdený.
Najmä `treeAvailable` nesmie byť bez ďalšieho dôkazu interpretované ako príznak lazy-loadu
navigácie a `count` ako dôkaz počtu kompletne načítaných zápasov či trhov.

## Potvrdené URL, nie odvodené adresy

Všetky uzly `SUPERSPORT`, `SPORT` a `COMPETITION` majú v tejto REST snímke neprázdne `url`.
`url: null` v používateľovom DOM výpise teda neznamená, že URL chýba v REST dátach.

- Pri každom `SUPERSPORT` sa číselná prípona URL zhoduje s jeho `id`.
  Konkrétne `20` → `/kurzy/hadzana-20`, `35` → `/kurzy/alpske-lyzovanie-35`.
  Tieto dvojice sú potvrdené snímkou, nie odhadnuté z názvu športu.
- Pri `SPORT` treba zachovať znamienko: `-1` → `/kurzy/futbal/futbal-muzi--1`.
  Rozdelenie reťazca na poslednej pomlčke by znamienko stratilo.
- Pri `COMPETITION` prípona URL zodpovedá `id`, nie `competitionAnnualId`:
  Európska liga má `/kurzy/futbal/futbal-muzi/europska-liga-3210`.

Porovnanie celočíselnej prípony vrátane znamienka vyšlo zhodne pri všetkých URL týchto troch typov.
Je to vlastnosť zachytenej snímky, nie univerzálny kontrakt routera. Implementácia má vždy používať
vrátené `url`; nemá ho skladať zo slugu, DOM atribútu ani ID. Používateľov zoznam názvov a
`SUPERSPORT` ID je so stromom zhodný; nepreukazuje však, čo stránka odošle pri kliknutí.

## REST ponuka – čo je a nie je overené

| Odpoveď / kandidát | Stav dôkazu | Čo poskytuje a čo nepreukazuje |
|---|---|---|
| `GET /rest/offer/v6/sports` | Zachytená HTTP 200 odpoveď | Navigačný strom, nie zápasy ani kurzy. Parametre `withLive=true` a `mySelectionWithLiveMatches=true` nedokazujú čisto pre-match obsah. |
| `GET /rest/offer/v1/matches/top` | Zachytená HTTP 200 odpoveď | Iba TOP_MATCHES; `onlyPrematch=false`. Nie kompletná ponuka športov, súťaží ani trhov. |
| `POST /rest/offer/v2/offer?limit=75` | Potvrdené novým záznamom hádzanej | `type=SUPERSPORT,id=20`; súťaže `type=COMPETITION,id=6021` a `id=9703`. Filter používa ID súťaže, nie ročníka. |
| `GET /rest/offer/v3/matches/8424987` | Potvrdený detail vybraného zápasu | `match.eventTables[].boxes[].cells[]`: 9 tabuliek a 40 buniek s kurzami, aj polčasy, góly a handicapy. |
| `prematch-stats` / `community-stats` | Pozorované sprievodné odpovede | Nie sú ďalšou kurzovou ponukou; rozšírenie ich nezachytáva. |

Starší samostatný HTTP klient posiela do `v2/offer` `type="SUPERSPORT"`, `id`, `limit`, `order="DATESTART"`,
`results=false`, `highlightAnyTime=false`, `matchViewFilters=[]` a `withLive=false`.
Jeho parser očakáva cestu `offerSuperSports[].tabs[].offerCompetitionAnnuals[].matches[]` a mapuje
`oppRows[0].oppsTab` podľa `oppHeaders`. Aktuálne však má pevný zoznam štyroch športov,
limit 300 a číta len prvú záložku a prvý riadok. To nemôže doložiť úplnosť všetkých zápasov a trhov.
Nový záznam potvrdil túto cestu k zápasom, ale nezávisí od uvedeného starého adaptéra.

**Potvrdený rozsah a zostávajúce neistoty:** tri ponuky majú `withLive=true`,
`pagination={page:1,nextPage:false,limit:75,offset:0,prevPage:false}` a zhodu načítaného
počtu zápasov s `matchesTotalCount` príslušného športového bloku. To nepreukazuje ďalšie stránky.
Len záložka Zápas obsahuje načítané zápasy; prázdna záložka s názvom trh nesprístupňuje.
Detail poskytuje ďalšie tabuľky mimo prehľadu. Nie je potvrdená výlučne predzápasová fáza
ani kontinuita kurzových aktualizácií: nový krátky záznam nemá prijatú zmenu predzápasového kurzu.

TOP odpoveď pre AC Milan oznamuje `countEventTables=97`, ale pôvodné `eventTables` a
`eventTableGroups` sú prázdne a `oppRows` obsahuje iba hlavný výsledok a dvojitú šancu.
Ukážky `UO` patria inému živému zápasu a nemajú prienik `oppId` s TOP snímkou.
Nepotvrdzujú protokol aktualizácií predzápasovej ponuky ani význam chýbajúceho `odd`.

## Implementované dynamické objavovanie a REST snímky

1. Rekurzívne prejsť `data.children` bez pevného zoznamu športov, ID, hĺbky a poradia kategórií.
   Uchovať aj neznámy `type`; nepreskakovať celú jeho vetvu. Počet uzlov nie je konštanta.
2. Indexovať uzly cez `(type, id)` v rámci zdroja a uchovať rodičovské hrany,
   pôvodné `url` a čas/rozsah snímky. `competitionAnnualId` viesť ako samostatnú väzbu,
   nie ako náhradu `competitionId`.
3. Oddeliť **objavenú kategóriu** od **pozorovanej ponuky** a od **preukázanej úplnosti**.
   Navigačný uzol s URL ešte neznamená, že máme jeho zápasy alebo trhy. Počty nesčítavať
   ako globálne pokrytie; dnešná snímka nepotvrdzuje ani univerzálnu úplnosť samotného stromu.
4. Ponuku viazať na kartu, generáciu a metadata získané pri začiatku požiadavky,
   nie na aktuálnu adresu pri dokončení odpovede. Telá požiadaviek sa nezachytávajú.
   Jednotku REST pozorovania tvorí natívny `contentTitle`, vybraná záložka,
   `matchView` a stránka/offset. To nie je odvodený filter: jeden šport môže mať jedinú súťaž,
   preto sa z počtu súťaží neodhaduje `SUPERSPORT` verzus `COMPETITION`.
5. V ponuke zachovať všetky dostupné zápasy a trhy. Zápas identifikovať jeho ID,
   trh cez príslušný `eventId` v kontexte zápasu a výber cez `oppId` (v TOP odpovedi pole `id`).
   Neodvodzovať trh iba z poradia buniek či textu `1`/`2` a nepovažovať hlavnú záložku za všetky trhy.
   Detail zachováva aj `boxes[].name`, pretože môže určovať tím alebo hranicu yes/no trhu.
6. Nový šport sa môže automaticky objaviť v katalógu bez zmeny zoznamu `SPORTS`.
   Použitie jeho trhov na arbitráž je samostatné rozhodnutie: vyžaduje potvrdený význam,
   zhodné vyhodnotenie u druhého zdroja a aktuálne kurzy. Neznámy šport/trh sa nesmie
   potichu premenovať na podporovaný ani zahodiť zo samotného katalógu.
7. Zachovať pasívny zber a súbežné, izolované karty pre prehľad, LIVE a vybrané detaily.
   Objavenie všetkých URL neoprávňuje rozšírenie robiť vlastné HTTP požiadavky alebo
   automaticky prechádzať celý web. Živý ping jednej karty nesmie omladiť kurzy inej.

Tieto pravidlá realizuje `surebet/tipsport_feed/prematch.py`; `hub.py` izoluje zdroje
a `/prematch` zobrazuje pozorované kurzy. `/catalog` poskytuje typované uzly a hrany.
Zdroj trhu zahŕňa aj konkrétny REST endpoint, natívny rozsah a čas pozorovania, nielen
adresu karty. TOP zápasy sa preto nepovažujú za športovú ponuku len preto, že boli zachytené
na športovej stránke. Prehľad uprednostní zobrazenie detailov a športovej ponuky pred TOP,
ponúkne filter športu odvodený z prijatých zápasov a rozlíši chýbajúcu odpoveď od platnej
odpovede s nulovým počtom zápasov.
Úplné kurzy všetkých kategórií v pasívnom režime vyžadujú, aby ich načítala samotná stránka;
samostatný strom to nezabezpečuje. Predzápasová vetva má vždy `usable: false` a nemapuje sa
do scannera, kým nebude potvrdená kontinuita aktualizácií a význam/fáza trhov.

Záznam florbalu a ešportov z 5. 11. 2026 doplnil potvrdenú schému riedkych `oppsTab`:
`null` a presná prázdna bunka `{id:0,eventId:0,label:"",odd:1,bettingEnabled:false}`
nie sú príležitosti. Nie je to zákaz skutočných vypnutých kurzov 1.0 s kladným ID.
Pozorované zápasy s `oppRows: []` ostávajú v katalógu zápasov bez vymysleného trhu.
Tento natívny príklad je pre `offer`; riedky TOP je zatiaľ iba syntetická regresia.
Podrobné počty a hranice dôkazu sú v [zistení 34](tipsport-observations.md).

Výber **Karta** na `/prematch` a `GET /prematch/snapshot?tab_id=<ID>` vracajú vlastnú ponuku
jednej karty bez prepísania jej cien inou kartou. Bez parametra zostáva zlúčený prehľad.
Rozšírenie 0.2.1 rozpoznáva aj detailové podstránky `/kurzy/zapas/<názov>/<id>/co-sa-tipuje`.
Identita vybraného zápasu je jeho ID, nie celý slug podstránky; zmena cesty aj tak vytvorí
novú generáciu bez zdedených kurzov. Na stránke, ktorá znovu použije cache bez nového REST,
treba manuálnu obnovu. V samotnom zázname detailové telo nebolo, preto nepreukazuje jeho trhy.

## Dôkazy potrebné na potvrdenie realtime feedu a úplnosti

Schémy športu, súťaže a detailu už neblokujú pasívne čítanie REST. Neoverené zostávajú
ďalšie stránky, načítanie iných záložiek, stav fázy zápasu a predzápasové aktualizácie.
Na ich analýzu sa používa iba bežný Chrome a používateľova manuálna navigácia;
nie automatizovaný prehliadač ani opakovanie blokovaných API požiadaviek.
Zo záznamu bezpečne vybrať iba verejnú športovú ponuku:

- metódu, cestu, športové query parametre a nevyhnutné verejné filtre požiadavky,
  bez hlavičiek, cookies, tokenov a autentifikačných údajov;
- príslušné telá športových odpovedí, identifikátory športu/súťaže/ročníka a časy prijatia;
- správanie pri ďalšej stránke alebo scrollovaní: pokračovací údaj, limit a dôkaz ukončenia zoznamu;
- zmenu záložky ponuky a detail s `eventTables`, popismi trhov a identitou výberov;
- aktualizáciu k výberu z tej istej snímky, odpojenie a návrat, aby sa overila kontinuita a čerstvosť.

Až tieto vstupy umožnia rozhodnúť, či športová/súťažná odpoveď obsahuje všetky zápasy,
či obsahuje všetky trhy a ako sa dokazuje predzápasová fáza a aktuálnosť. `inLive`, `count`,
úspešná HTTP odpoveď ani samotné budúce `dateClosed` tieto vlastnosti nedokazujú.
