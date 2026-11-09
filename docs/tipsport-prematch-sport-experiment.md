# PRE-MATCH: detailné kurzy udržiavané iba športovou kartou

## Otázka a hranica dôkazu

Prijíma prirodzene otvorená športová karta `MID/UO` aj pre príležitosti z detailných trhov,
keď je detail zápasu zatvorený? Rozšírenie **0.3.3** opravuje zber dôkazov jednorazového automatu:
vložený odkaz → príprava kariet → 15 minút bez detailu → kontrola → uložený report.
Neudržiava socket zatvoreného detailu a nevytvára priame REST požiadavky ani umelé subscriptions.
PRE-MATCH zostáva `SNAPSHOT_ONLY`, `usable: false`; scanner sa nemení.

Porovnáva sa celá počiatočná natívna odpoveď `/rest/offer/v3/matches/{id}`, predikcia z oprávnených
`UO` a nová natívna kontrolná odpoveď. Zachované sú celé `eventTables`, `boxes`, `cells`, ich ID,
ceny aj neaktívne bunky a bunky bez ceny. „Celá“ znamená celý zachytený REST obsah, nie záruku všetkých záložiek webu.
Identita príležitosti je `oppId` spolu s `eventId`, nie pozícia bunky alebo názov trhu.
Detailová bunka používa natívne `active`, ponuka TOP/offer `bettingEnabled`; report ich oddeľuje
od ceny aj od prítomnosti bunky. Chýbajúca cena/odstránená bunka/vypnutie nie sú ten istý stav.

**Nula zmien = nejednoznačný výsledok.** Počty správ, pingy, JOIN ani zhodná kontrolná snímka
nedokazujú úplnú kontinuitu. Ani úspešný experiment nepotvrdzuje budúce aktualizácie celého webu.

## Automatický 15-minútový test

1. V `chrome://extensions` obnov rozšírenie z priečinka
   `surebet/tipsport_feed/chrome_extension` a skontroluj aktuálnu verziu **0.4.2**.
2. Starý receiver ukonči cez **Ctrl+C** a spusti nový:

   ```bash
   cd ~/Projekty/surebet-scanner
   source venv/bin/activate
   python -m surebet.tipsport_feed.receiver
   ```

3. Vyber aktívnejší PRE-MATCH zápas ideálne **30–60 minút pred začiatkom**, ktorý zostane
   PRE-MATCH počas celého testu. Uprednostni zápas prirodzene zobrazený v aktuálnej športovej
   ponuke a nedávny pohyb handicapu/totals; samotná blízkosť začiatku pohyb nezaručuje.
   Skopíruj odkaz `/kurzy/zapas/.../<id>` (aj `/co-sa-tipuje` je podporované).
   Ak už máš tento zápas otvorený, pred spustením jeho karty zatvor. Automat ich nebude zatvárať za teba.
4. V popupe vlož odkaz a klikni **Spustiť 15-minútový test**. Od tejto chvíle už nič neprepínaj:
   meranie sa zapne samo, karty pripraví automat a na konci otvorí lokálny report.

Športová URL sa vyberá zo skutočne zachyteného katalógu podľa `match.superSportId`, nie odhadom
zo slugu. Pred prípravou úvodnej snímky musí potvrdiť, že zvolený zápas je aj v zachytenej
TOP/offer ponuke svojej športovej karty. Počká na dokončenie natívnych požiadaviek a čítania
tiel, potvrdenie fronty receiverom a aspoň sekundu bez novej REST snímky.
Ak zápas chýba, skončí chybou **„Športová ponuka neobsahuje zvolený zápas“** ešte pred
obnovou úvodného detailu a časovačom. Vyber zápas z aktuálnej ponuky športovej stránky;
neprítomnosť v zachytenej stránke sama neznamená, že ho celý šport neponúka.

Po úspešnej príprave automat raz obnoví úvodný detail a čaká na celú čerstvú snímku z vlastnej
karty. Až po jej **fyzickom zatvorení** začne 15-minútový interval.
Načítanie stránok pred intervalom a kontrolná snímka po ňom sú navyše.

Chrome a receiver nechaj spustené a počítač neuspi. Popup môžeš zavrieť. Neotváraj ďalšiu kartu
toho istého zápasu a nemeň športovú kartu. **Zastaviť test** funguje aj počas prípravy.
Zmena zdroja, strata merania, reštart alebo odmietnutie prístupu test zastavia; automat nepokračuje
ďalším pokusom. Ak chýba natívny detail/katalóg/ponuka, po časovom limite skončí bez odhadov.
Pri finálnej kontrole uzná iba vlastnú kontrolnú kartu a generáciu.

Na automatický postup nepotrebuješ `PHASE`, monitor, `--record` ani príkaz na tvorbu reportu.
Receiver uloží **`report.md`**, **`report.json`**, **`capture.jsonl`** a statický HTML report do nového
dočasného priečinka mimo projektu. V otvorenom reporte stiahni **skutočný súbor `report.json`**
a pošli ho ako prílohu, nie ako adresu `127.0.0.1`. Nový JSON obsahuje výsledok, obe celé natívne
snímky a pôvodné sanitizované dôkazy; analýza nepotrebuje bežiaci receiver.
HTML archív používa relatívne odkazy na súbory. Cestu nájdeš aj v popupe; na dlhší archív
si súbory ulož mimo dočasného adresára.
Záznam možno nezávisle prehrať; `measure_receipt` uchováva skutočné prijaté seq/časy vynechaných
cudzích správ, nie ich ceny ani vymyslené wire správy. Počty UO sa tým nezvyšujú.

Voliteľné nezávislé prehratie stiahnutého JSONu, aj po zastavení receivera:

```bash
cd ~/Projekty/surebet-scanner
source venv/bin/activate
python -m surebet.tipsport_feed.capacity_report \
  --experiment-json "$HOME/Downloads/report.json" \
  --out /tmp/tipsport-PM-offline-report.md
```

Starý JSON bez vložených dôkazov nemožno nezávisle prehrať. Chýbajúce historické connect/JOIN
udalosti sa nedajú spätne doplniť; pri starom behu zostane táto časť neznáma.
Poškodený riadok nového JSON archívu prehratie odmietne s jeho indexom
`evidence.records[index]`; nesmie ho potichu zahodiť a vyhlásiť zvyšok za úplný dôkaz.
HTML zobrazuje aj zaznamenané dôvody prerušenia, nielen chýbajúce metadáta.

Ručný variant zostáva pod **Stav a ručné ovládanie**. Nasledujúce kroky nie sú potrebné pre automat.

## Ručný postup (voliteľný)

### 1. Príprava

1. Ak už beží aktuálny receiver 0.4.2, ponechaj ho spustený. Starší proces ukonči až po uložení jeho výsledkov.
2. V `chrome://extensions` obnov rozšírenie z priečinka
   `surebet/tipsport_feed/chrome_extension`. Skontroluj aktuálnu verziu **0.4.2**.
3. V popupe nechaj **Auto-resync vypnutý**. Testuj v bežnom Chrome, nie automatizovaným prehliadačom.
4. Jeden beh = jeden zápas a nové ID experimentu. Zatvor iba staré meracie karty.
   Nemeň nastavenia účtu, IP ani prihlasovanie kvôli testu.

Ak receiver ešte nebeží, v novom termináli spusti kompletný príkaz:

```bash
cd ~/Projekty/surebet-scanner
source venv/bin/activate
python -m surebet.tipsport_feed.receiver
```

Terminál nechaj bežať. Ručný export cez popup nepotrebuje `PHASE`, `--record` ani druhý server.
Voliteľné sprísnenie príjmu: k receiveru pridaj `--extension-id` so skutočným ID z `chrome://extensions`.
Monitor RAM/CPU nie je podmienkou porovnania; jeho postup je v [meraní kapacity](tipsport-capacity-test.md).

### 2. Zvoľ športovú kartu

1. Manuálne otvor jednu PRE-MATCH športovú stránku Tipsportu, napr. futbal.
2. V jej popupe zapni **Merací režim kapacity** a klikni **Zvoliť kartu pre test (šport / LIVE prehľad)**.
3. Raz klikni **Obnoviť aktívnu kartu (nový snapshot)**. Počkaj na načítanie ponuky.
4. Znova otvor popup a skontroluj cestu a ID zvolenej športovej karty.

Obnova cez popup musí vyvolať skutočnú novú navigáciu pred výberom detailu. Až tak možno
pri nulových stratách a súvislej sekvencii dokladať aj neprítomnosť MID/ODDS. Pri iba pripojení
k už bežiacej stránke zostáva negatívny dôkaz neúplný. Vypnutie/zapnutie merania bez novej
navigácie kontinuitu neobnoví; nový beh začni na nových meracích kartách.

Táto konkrétna karta zostane otvorená a bez navigácie celý interval. Iná karta rovnakého športu
sa automaticky nepovažuje za ten istý zdroj. Ak sa nezachytila jej ponuka TOP/offer, označenie
„iba detail“ bude neznáme; neprítomnosť dát sa nenahrádza odhadom podľa DOM.

### 3. Počiatočný detail a jeho zatvorenie

1. Z tejto ponuky otvor **ručne v druhej karte** jeden zápas `/kurzy/zapas/.../<id>`.
2. V popupe detailu klikni **Sledovať testovací zápas (meranie)**.
3. Raz klikni **Obnoviť aktívnu kartu (nový snapshot)**.
4. Znova otvor popup a počkaj, kým experiment ukáže načítané detailné ceny.
   Na `/status` je celý výsledok v `capacity.prematch_experiments`, vrátane `baseline.body`.
5. Zapíš ID a názov zápasu. **Fyzicky zatvor detailovú kartu.** Nestačí prepnúť na inú kartu
   ani odpojiť debugger. Športovú kartu nechaj otvorenú.

Počiatočná snímka ostane uložená aj po odstránení detailového zdroja. Interval sa začína až
udalosťou zatvorenia tejto karty. Správy detailu ani iných kariet nie sú dôkazom pokračovania
odberu zo športovej karty. UO po úvodnej snímke a pred zatvorením slúži iba ako **warmup**
počiatočnej ceny intervalu; pôvodný REST ani jeho ceny sa neprepíšu. Staršie UO úvodnú snímku
nesmie prepísať. Report oddeľuje pôvodnú cenu, začiatok okna a športovú predikciu.

### 4. Interval iba so športovou kartou

Nechaj napr. **10–20 minút** bez ďalších detailov toho istého zápasu; nie je to záťažový test.
Vyberaj zápasy, pri ktorých sa ceny bežne menia, ale výsledok netlač opakovanými reloadmi.
Nemeň cestu športovej karty, nereštartuj receiver/rozšírenie a nevypínaj meranie.

Zaznamenávajú sa skutočné `tab_id`, generácia, `socket_id` a `MID` namespace. Do predikcie
pokračujúceho odberu vstupujú iba ceny zo zvolenej športovej karty v uzavretom intervale.
Počet UO správ sa uvádza zvlášť od počtu cenových buniek a od počtu pokrytých zmien.

### Čo dokazuje odber

- Prijaté `40/MID<matchId>sk,...` je potvrdenie pripojenia namespace na konkrétnom sockete.
  Odoslané `40/...` je iba pokus o pripojenie, nie jeho potvrdenie.
- Odoslaný `JOIN_ROOM` s `room=ODDS` na **tom istom sockete a MID** je žiadosť o kurzový odber.
  Nie je to potvrdenie jej vybavenia ani dôkaz prijatých kurzov.
- Až prijaté `UO` z viazanej športovej karty/generácie, s pravým socketom a doslovným MIDsk,
  po fyzickom zatvorení detailu a pred koncom intervalu je dôkaz prijatej aktualizácie.
- Cesta, generácia a inštancia musia byť známe a presne zhodné; chýbajúce pole nie je wildcard.
  Socket musí mať už v čase UO nezávisle zachytené metadáta `pm_socket`, `ns_seen` alebo `ns_join`
  z toho istého zdroja. Samotný riadok UO nesmie potvrdiť svoj vlastný pôvod. Neoverené UO sa vylúči
  a report uvedie `UO_SOURCE_NOT_VERIFIED`; neúplné viazanie je `SPORT_BINDING_INCOMPLETE`.
  Ani TOP/offer bez úplného pôvodu neurčuje, či je príležitosť detail-only. Nepokrytý rozdiel pri
  neúplných dôkazoch sám osebe nepreukazuje stratu natívneho odberu.
- Ping iného socketu nepotvrdzuje zdravie daného odberu. Metadáta z prípravy sa uchovajú;
  pripojenie a JOIN sa nemusia počas tichého intervalu opakovať.
- `subscription` uvádza tieto dôkazy osobitne po socketoch. `continuity.missing_evidence`,
  `diagnostics` a `reasons` vysvetlia `UNKNOWN`: napr. chýbajúci handshake, prijatý MID connect,
  ODDS JOIN alebo aktivita správneho socketu v okne.


### 5. Ukončenie intervalu a kontrolný detail

1. **Ešte pred otvorením detailu** na športovej karte klikni v popupe
   **Ukončiť interval bez detailu**.
2. Až potom **ručne otvor ten istý zápas v novej karte**.
3. Počkaj na kontrolnú snímku. Ak sa načítala pred pripojením rozšírenia, urob jeden manuálny
   reload kontrolnej karty. Pri obmedzení prístupu už neobnovuj nič; platia pravidlá nižšie.
4. Znova otvor popup. Skontroluj výsledok a počty pokrytých/nepokrytých zmien.
5. Počkaj na **frontu merania 0** a klikni **Uložiť report testu**. V lokálnom reporte stiahni skutočný **`report.json`**.
   Obsahuje obe celé snímky aj pôvodné `evidence.records`; prvý export daného UUID je nemenný.
6. Vypni meranie. Receiver môže zostať spustený; pred jeho ukončením si súbory odlož mimo dočasného adresára.

Tlačidlo ukončenia vytvorí hranicu na samotnom športovom zdroji. Jeho neskoršie UO už nesmie
spätne opraviť výsledok. Predčasné otvorenie kontrolného detailu zneplatní atribúciu:
nový detail mohol ovplyvniť odbery ešte pred koncom experimentu.
Prvá platná kontrolná snímka sa pre tento experiment zachová. Ďalší reload ani návrat ceny
nesmie spätne vymazať prvý zistený nesúlad; ďalšie porovnanie patrí do nového behu.

Medzi kliknutím a novou REST snímkou je **medzera kontrolného zberu**. Nesúlad môže zahŕňať
aj zmenu z tejto medzery; sám neurčuje okamih ani príčinu straty odberu. Uveď jej trvanie
v interpretácii a po ukončení intervalu otvor kontrolný detail bez zbytočného čakania.

### 6. Prenosný report aj pri ručnom teste

Tlačidlo **Uložiť report testu** používa rovnaký atómový export ako automat, ale iba pre zvolený
ručný experiment (PRE-MATCH alebo LIVE LMJPID). Uloží Markdown, JSON s pôvodnými dôkazmi,
`capture.jsonl` a statický HTML report. Bez počiatočnej aj kontrolnej snímky zostáva porovnanie
nevyhodnotené; pri prerušení môžeš uložiť diagnostický report.

Na nezávislé vyhodnotenie stiahnutého JSONu použi príkaz `--experiment-json` uvedený vyššie.
`--record` zostáva voliteľný priebežný audit podľa [merania kapacity](tipsport-capacity-test.md),
nie podmienka ručného PRE-MATCH testu.

Samostatná sekcia **PRE-MATCH** obsahuje:

- zvolený športový zdroj, pôvod oboch detailov a hranice intervalu;
- prijaté športové UO správy/položky a osobitne vylúčené detailové, cudzie a neskoré správy;
- počet zmenených príležitostí, zmien pokrytých športovou kartou a nepokrytých zmien;
- rovnaké počty pre detail-only príležitosti vrátane vypnutia/zapnutia, zmiznutia/pribudnutia a straty ceny;
- drift po natívnych trhoch a príležitostiach: `oppId`, `eventId`, počiatočná/predikovaná/kontrolná cena a dostupnosť;
- známe medzery a výpadky, oddelene od absencie pozorovaného výpadku.

Počty pokrytých/nepokrytých zmien znamenajú **rozdiely od počiatočného stavu športového okna
po kontrolnú snímku**, nie počet všetkých cenových pohybov na serveri. Zmeny pred zatvorením
sú samostatný warmup, nie dôkaz športového odberu. Medzitým zmenená a vrátená cena môže uniknúť.
Nesprávna predikcia je nesúlad aj vtedy, keď počiatočná a konečná cena sú rovnaké.
Bez oboch platných snímok je porovnanie **nevyhodnotené** (`null`), nie nula zmien ani odstránenie
všetkých pôvodných cien. Počas natívneho REST prenosu môže byť poradie zmien nejednoznačné:
čas CDP zachytenia nie je serverová verzia celej knihy.

| Výsledok | Čo smieme povedať |
|---|---|
| `COVERED` | Aspoň jedna číselná detail-only cenová zmena bola prijatá športovým UO a porovnaný stav súhlasí. Platí iba pre pozorované zmeny, nie úplnú kontinuitu. |
| `MISSED` | Aspoň jeden kontrolný rozdiel ceny/dostupnosti alebo nesúlad predikcie nevysvetlili oprávnené športové UO. Medzera kontrolného zberu stále bráni presnému datovaniu. |
| `NO_SUBSCRIPTION` | Pri doloženom zbere celej natívnej navigácie a bez straty merania nebol na zdravom zachytenom sockete doložený príslušný MID/ODDS odber. Samotné ticho alebo chýbajúca telemetria nestačia. |
| `AMBIGUOUS_NO_CHANGES` | Chýba rozhodujúca detail-only cenová zmena. Platí aj pri pohybe iba hlavného kurzu či úspešne porovnanej zmene samotnej dostupnosti. |
| `INVALID_EVIDENCE` / `ABORTED` | Interval je kontaminovaný, prerušený alebo zastavený; nevyvodzuj úplnosť odberu. |
| Čakajúci stav | Chýba počiatočná snímka, fyzické zatvorenie, ukončenie alebo kontrolná snímka. |

Prázdny tok UO nerozlišuje tichý trh od chýbajúceho odberu. Pozorované uzavretie socketu,
odhlásenie namespace alebo strata meracích správ je samostatný dôkaz prerušenej pozorovateľnosti;
zhodné ceny ho nevymažú. Pole `continuity.proven` zostáva vždy `false`.

`all_prices_match` hodnotí ceny; `all_states_match` aj dostupnosť. Zhodné ceny pri vypnutej
príležitosti preto nesmú skryť drift. Explicitný príznak `active` v UO sa hodnotí iba ak je
skutočne prítomný; chýbajúci príznak sa nedopočíta z kurzu. Syntetický test dostupnosti nie je
dôkazom, že reálny Tipsport posiela taký príznak v UO. Pri nepozorovanom formáte sa zmena
dostupnosti uvedie ako nepokrytá, nie ako domyslená aktualizácia.

### Rozhodujúci ďalší beh

Cieľom je **aspoň jedna rozdielna číselná cena detail-only príležitosti** medzi stavom po zavretí
a kontrolou. Pri `COVERED` skontroluj konkrétne `oppId/eventId`, športový socket a predikciu
oproti kontrole. Pri `MISSED` skontroluj konkrétny nepokrytý trh a časovú medzeru kontroly.
Pri `NO_SUBSCRIPTION` nehodnoť rozsah detailných trhov: predpoklad požadovaného odberu nebol
splnený. Pri `AMBIGUOUS_NO_CHANGES` zopakuj samostatný beh na inom aktívnom zápase.
Nedoplňuj subscriptions, nezvyšuj počet otvorených detailov a neudržiavaj zatvorené sockety.

## Stop a ďalšie športy

**Pri HTTP 401/403/429, odmietnutom WS, opakovaných výpadkoch alebo degradácii okamžite zastav test.**
Rozšírenie experiment pri zaznamenanom odmietnutí/prerušení zastaví; nenahrádza to dohľad človeka.
Vypni meranie, nepridávaj karty ani reloady, zapíš čas, cestu, stav a príznaky. Ulož screenshot;
pokiaľ obmedzenie pokračuje, prestaň testovacie karty sledovať. Žiadne obchádzanie ochrany.

Až bez obmedzení zopakuj rovnaký samostatný postup napr. pre futbal, hokej, tenis alebo hádzanú.
Automatické behy spúšťaj jednotlivo novým odkazom a tlačidlom; každý dostane vlastné UUID a súbory.
Pri ručnom variante má každý beh nový `PHASE`. Zaujímajú nás meniace sa vedľajšie trhy, nie počet kariet.
Pred zdieľaním skontroluj záznam; drž ho mimo repozitára.
Až reálne výsledky môžu odôvodniť samostatné rozhodnutie o architektúre detailových odberov.
