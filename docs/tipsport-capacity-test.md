# Tipsport: merací režim kapacity a postup T1–T4

Základ merania **0.3.0**, aktuálne rozšírenie **0.4.2**. Meranie je predvolene vypnuté.
Cieľom je zistiť rozsah pozorovaných odberov, pokrytie aktualizácií a lokálne nároky.
Výsledok lokálneho mocku **nie je limit Tipsportu ani súhlas so záťažovým testom**.

Súvisí: [architektúra](tipsport-live-feed.md), [pozorovania](tipsport-observations.md),
[obmedzenia](tipsport-known-issues.md), [spustenie rozšírenia](../surebet/tipsport_feed/README.md).

**Aktuálny stav:** prvý reálny LIVE beh zachytil číselné detail-only zmeny, ale prehľad ich cez
MID/UO nepokrýval (`NO_SUBSCRIPTION`, [zistenie 45](tipsport-observations.md#45-prvý-rozhodujúci-reálny-live-beh-hoffenheim--schalke-bez-miduo-odberu-prehľadu)).
[PRE-MATCH hypotéza](tipsport-prematch-sport-experiment.md) a posúdenie ostatných LIVE kanálov ostávajú otvorené.
Automat jedného odkazu nemení T1–T4 na plošné otváranie detailov ani neudržiava ich sockety.

## Ručný LIVE LMJPID test: otvorený detail a potom iba prehľad (0.4.2)

**Horný 15-minútový automat naďalej meria MID/UO a úvodný detail zatvára.**
Na skúmanie LMJPID použi nasledujúce ručné ovládanie. Nepridáva sa automatické
prechádzanie zápasov, vlastný REST, subscriptions ani retencia socketov.

### Postup v bežnom Chrome

1. Reštartuj receiver podľa [README](../surebet/tipsport_feed/README.md), obnov rozšírenie
   v `chrome://extensions` na **0.4.2**. Starý Python proces novú funkciu neposkytuje.
2. Otvor novú LIVE športovú/prehladovú kartu. V popupe rozbaľ **Stav a ručné ovládanie**,
   vypni auto-resync, zapni meranie a prípadne **Sledovať aktívnu kartu (pridať)**.
   Klikni **Obnoviť aktívnu kartu (nový snapshot)** a počkaj na `CONNECTED`.
   Až potom klikni **Zvoliť kartu pre test (šport / LIVE prehľad)**.
   Použi skutočnú aktuálnu cestu karty; po jej zmene ju treba zvoliť znova.
3. Z tohto prehľadu ručne otvor LIVE detail v druhej karte. Vyber zápas, ktorý pravdepodobne
   neskončí počas nasledujúcich približne 10 minút. Klikni **Sledovať aktívnu kartu (pridať)**,
   **Sledovať testovací zápas (meranie)** a **Obnoviť aktívnu kartu (nový snapshot)**.
   Počkaj na plnú úvodnú LM REST snímku a stav testu `detail_open`.
4. Detail **nechaj otvorený 2–5 minút**, ideálne počas skutočného pohybu cien. Potom na ňom
   klikni v popupe **Obnoviť aktívnu kartu (nový snapshot)**, nie iba Cmd+R.
   Tlačidlo najprv uloží `live_lm_control` a až potom vyvolá bežný reload stránky.
   Nová natívna snímka je kontrola otvoreného detailu; plánovaný reload leží mimo cenového okna.
   Fáza testu pritom zostáva `detail_open`. Prijatie kontroly overíš cez odkaz
   **LMJPID experiment … (stav JSON)**: `stages.detail_open.final` musí obsahovať kontrolnú
   snímku s `at` a `version`, nie `null`. Až potom detail zatvor.
5. Po prijatí kontroly detailovú kartu **fyzicky zatvor**. Pôvodná snímka aj kontrola ostávajú
   uložené. Odteraz sa pripúšťa iba presne viazaný LIVE prehľad, nie starý ani kontrolný detail.
6. Nechaj iba tento prehľad otvorený ďalších približne **5–10 minút**. Potom v jeho popupe
   klikni **Ukončiť interval bez detailu**. Pred touto značkou neotváraj ďalší detail zápasu.
7. Ručne otvor ten istý LIVE detail v novej karte a počkaj na kompletnú finálnu snímku.
   Počkaj na **frontu merania 0** a v popupe klikni **Uložiť report testu**. Ukladanie je dostupné po dokončení alebo
   pozastavení/chybe; prvý export daného UUID je nemenný.
8. Stiahni a pošli **súbor `report.json`**, nie localhost adresu. Obsahuje všetky tri natívne
   snímky v príslušných fázach a pôvodné sanitizované `evidence.records`.

Pri HTTP 401/403/429 alebo odmietnutom WS sa meranie pozastaví. Pri strate merania, odpojení
alebo konci zápasu test ukonči a ulož diagnostiku; neskúšaj obchádzanie, reload slučky ani ďalšie zápasy.
Každý nový beh začni čistým výberom a novými meracími kartami. Na PRE-MATCH použi
[samostatný postup](tipsport-prematch-sport-experiment.md), nie LIVE detail ako náhradu.

### Čo report znamená

- `stages.detail_open`: baseline → explicitná kontrolná značka → kontrolný REST;
  ceny smie viesť iba pôvodný detail s presnou inštanciou/kartou/generáciou/cestou a doloženým socketom.
- `stages.overview_only`: fyzické zatvorenie → explicitný koniec → finálny REST;
  ceny smie viesť iba viazaný prehľad. Detailové a neskoré LM nie sú dôkazom spoločného odberu.
- Namespace connect request, prijatý ACK a cenové LM sú odlišné dôkazy.
  **JOIN_ROOM ODDS sa pri LMJPID nepredpokladá**; patrí k samostatnej MID/UO hypotéze.
- Porovnávajú sa všetky identifikované bunky `(oppId,eventId)`: cena, `active`, prítomnosť,
  pridané/odstránené príležitosti a výmena `eventId`. Tabuľky, boxy a celé telá sa nestrácajú.
- `COVERED` vyžaduje skutočnú číselnú detail-only zmenu, zhodnú predikciu a dosiahnutú kontrolnú verziu.
  `MISSED` znamená nepokrytý kontrolný rozdiel, nie určený čas/príčinu straty.
  `NO_SUBSCRIPTION` vyžaduje úplný bezstratový zber navigácie bez cieľového LMJPID odberu;
  bez takého dôkazu zostáva `UNKNOWN`. Ticho alebo iba dostupnostné zmeny sú
  `AMBIGUOUS_NO_CHANGES`, nie rozhodujúce cenové potvrdenie.
- Verziovaný dekóder podporuje natívny `LM {patch, version}`; REST používa oddelenú obálku
  `matchPatches.patches`. Zistenie 47 potvrdilo úplnú kontrolnú zhodu 12 skutočných LM patchov.
  Neznámy obsah ostane v pôvodnom rámci a dá `UNKNOWN/UNSUPPORTED_LM_SCHEMA`, nie falošnú predikciu.
  Medzera verzií, chyba patchu a strata merania sa nezahoja ďalším patchom.
- `continuity.proven` je vždy `false`; aj zhoda koncových stavov môže prehliadnuť zmenu a návrat
  medzi snímkami. `missing_evidence`, `reasons` a slovenské `diagnostics` vysvetlia konkrétne chýbajúce dôkazy.
  Rovnaký výsledok jedného zápasu nepreukazuje spoločný odber ostatných zápasov.

Nezávislé prehratie uloženého súboru funguje aj bez receivera:

```bash
cd ~/Projekty/surebet-scanner
source venv/bin/activate
python -m surebet.tipsport_feed.capacity_report \
  --experiment-json "$HOME/Downloads/report.json" \
  --out /tmp/tipsport-LMJPID-offline-report.md
```

Vývojárske overenie je iba localhost: `python -m surebet.tipsport_feed.e2e_lmjpid`.
Mockové LM rámce sú výslovne syntetické; overujú merací prístroj, nie natívny wire protokol.

## Jednoklikový LIVE MID/UO test detailu cez hlavný prehľad

Rozšírenie rozpozná LIVE/PRE-MATCH odkaz a zachová postup odkaz → Štart → 15 minút → report.
Rozhodujúci je konkrétny detail-only cenový pohyb, nie počet správ ani zhodné tiché snímky.
LIVE výsledok je kontrola LIVE odberov a merania, nie dôkaz rovnakého správania PRE-MATCH.

### Spustenie reálneho testu

1. Reštartuj receiver a obnov rozšírenie na **0.4.2** podľa [balíkového README](../surebet/tipsport_feed/README.md).
   Tento automat nemení meranie MID/UO na meranie otvoreného LMJPID detailu.
2. V bežnom Chrome vyber už prebiehajúci zápas, ktorý pravdepodobne potrvá aspoň ďalších 15 minút.
   Skopíruj jeho `/live/zapas/.../<id>` a zatvor ostatné detaily toho istého zápasu.
3. V popupe vlož odkaz a klikni **Spustiť 15-minútový test**. Režim musí byť **LIVE**.
4. Nič ďalšie neotváraj ani neobnovuj. Chrome aj receiver nechaj bežať a počítač neuspi.
   Príprava a kontrolné načítanie sú navyše k 15-minútovému oknu.
5. Z automaticky otvoreného reportu stiahni **report.json**; zdieľaj súbor, nie localhost URL.
   Pri skončení zápasu, strate dát alebo odmietnutí sa beh zastaví, nevyberie náhradný zápas.

### Priebeh a dôkazy

1. Rozšírenie po používateľskom Štart vytvorí iba vlastný detail a hlavný prehľad `/live`.
   Capture pripojí pred natívnou navigáciou. Existujúce cudzie karty nemení; iný otvorený detail
   toho istého zápasu je dôvod nespustiť test.
   Pri úvodnom natívnom prechode `/live` na športovú URL môže pred baseline prípravný prehľad
   raz fyzicky zavrieť a vytvoriť čistý na skutočne pozorovanej športovej ceste. Pôvodný zdroj
   ani rozčítaný REST nepreznačuje; oba streamy musí získať nová karta sama. Nie je to resync
   po odmietnutí alebo strate merania; ďalšie presmerovanie už beh zastaví.
2. Overí zápas v údajoch konkrétnej prehľadovej karty, nie cez globálne vybraný LIVE zdroj receivera.
   Po príprave prehľadu raz obnoví vlastný úvodný detail pre čerstvú celú natívnu LM odpoveď
   `/rest/offer/v3/live/matches/{id}/patches`. Zachová pôvodné telo, ID, eventTables/boxes/cells,
   ceny a dostupnosť. Existujúci LM parser rozpoznáva plnú hodnotu a patche prítomné v tej istej odpovedi;
   nevzniká všeobecný engine neznámych LM WebSocket patchov.
3. Až po fyzickom zatvorení detailu začne 900-sekundové okno. Do cenovej predikcie vstúpi len UO
   z presne viazanej prehľadovej karty/inštancie/generácie/cesty/socketu a správneho MID.
   Metadáta musia socket nezávisle doložiť už pri prijatí UO. Detailové, cudzie a neskoré UO sa vylúčia.
   LE/LMEG slúžia na identitu a rozsah hlavného prehľadu, nie ako náhradný dôkaz aktualizácie detailného trhu.
   Prijaté LM udalosti a stavové/skórové správy sa nesmú zameniť za oprávnené UO.
4. Po explicitnom konci okna automat otvorí jednu vlastnú kontrolnú kartu a porovná úplné zachytené
   stavy po oppId/eventId: cenu, dostupnosť, pridanie/odstránenie a chýbajúcu cenu.
   Detail-only znamená neprítomnosť v zachytenom hlavnom prehľade pri úvodnej snímke.
   Pri chýbajúcom pôvode/prehľade je táto klasifikácia neznáma, nie odhad.
5. Automat uloží HTML, Markdown, JSON s pôvodnými sanitizovanými dôkazmi a JSONL; JSON sa dá
   prehrať bez receivera. Report oddelí MID connect, ODDS žiadosť, UO, LM, vylúčené zdroje a medzeru
   kontrolnej snímky. `COVERED` potrebuje skutočnú detail-only cenovú zmenu a zhodu porovnaného stavu;
   ostatné závery sú `MISSED`, doložené `NO_SUBSCRIPTION` a `AMBIGUOUS_NO_CHANGES`.
   `continuity.proven` ostáva vždy `false`; nepokrytý rozdiel cez kontrolnú medzeru neurčuje okamih straty.

### Zachovanie a overenie

Pri skončení zápasu, chýbajúcej plnej snímke, strate zdroja/merania, reštarte či odmietnutí
test uloží neúplný výsledok a skončí bez náhradného zápasu alebo ďalšieho pokusu.
Zachová sa PRE-MATCH automat, T1–T4 aj bežný LIVE feed; test nemení `usable`, pravidlá stale ani trhy scannera.
Žiadne vlastné Tipsport REST, umelé subscriptions, socket retention, prihlasovanie ani stávky.
Vývojárske overenie je výhradne offline a Chrome proti localhost mocku; reálny beh spúšťa používateľ
v bežnom Chrome. Skrátené Chrome scenáre overujú štyri výsledky, zdrojové hranice, dostupnosť/topológiu,
odmietnutie bez retry a prenosný export. Ani úspešný mock nie je dôkaz reálneho odberu Tipsportu.

## 1. Hranice a bezpečnosť

- Používateľ ručne otvorí bežný Chrome a niekoľko stránok, ktoré by bežne prezeral.
  Pre T1–T4 žiadny rotátor, plošné otváranie, crawler ani vývojársky automatizovaný prehliadač proti Tipsportu.
- Rozšírenie iba pozoruje natívnu premávku cez CDP Network. Na Tipsport nevytvára vlastné
  požiadavky, nemení ich, neprihlasuje sa a nestavia. Počas merania nechaj **auto-resync vypnutý**.
- Hlavičky, cookies, `sid`, tokeny, tikety a telá odchádzajúcich aplikačných správ sa neodosielajú.
  Identita session namespace sa nahrádza `Sredacted`; neznáme namespaces sa agregujú pod `other`.
- **Pri HTTP 403/429, odmietnutí WebSocketu alebo degradácii pozastav test.** Vypni meranie,
  nepridávaj karty ani reloady, zapíš čas a okolnosti a ulož screenshot. Ak odmietanie pokračuje,
  ukonči sledovanie testovacích kariet. Neskúšaj meniť identitu, IP, hlavičky či obchádzať ochranu.
- VOP k tomuto použitiu nie sú overené; `robots.txt` nie je povolenie. Automatizovaný rotátor,
  hromadné odbery a záťažové testovanie vyžadujú výslovné povolenie Tipsportu a nie sú implementované.
- Záznamy ukladaj mimo repozitára. Aj filtrovaný záznam pred zdieľaním skontroluj.

## 2. Čo sa zbiera

V popupe zapni **Merací režim kapacity**. Nastavenie je uložené v `chrome.storage.local`;
nová inštalácia má hodnotu `false`. Už otvorené LIVE sockety sa začnú počítať pri zapnutí,
ale ich staršie subscriby ani REST odpovede sa nedajú spätne zrekonštruovať. Pre čistý začiatok
urob **jeden manuálny reload** sledovanej karty po zapnutí merania.

Pre všetky sledované karty sa merajú verejné názvy `LE*`, `LMEG*`, `MID<id>…`, `LMSID<id>…`,
`LMJPID<id>…`, `F_MATCH<id>`; session/bus/ostatné majú iba anonymné počty. Sledujú sa smery
rámcov, pripojenie/odhlásenie namespace, žiadosti `JOIN_ROOM`/`LEAVE_ROOM`, prijaté mená udalostí,
HTTP chyby `/rest/`, pokusy o WS, uzavretia, chyby a odmietnutia. **Handshake nie je aktualizácia.**
V heartbeate je najviac 12 najčastejších mien udalostí na namespace; všetky verejné namespaces,
celkové počty rámcov a celkové počty udalostí sa zachovávajú.

**Obsah sa prenáša iba pre explicitné testovacie zápasy:**

1. Otvor natívny LIVE detail `/live/zapas/<názov>/<id>` v bežnom Chrome.
2. V jeho popupe klikni **Sledovať testovací zápas (meranie)**.
3. Klikni **Obnoviť aktívnu kartu (nový snapshot)**.

Najviac päť ID súčasne, výber sa uchováva v `chrome.storage.session`. Výber je podľa ID,
preto sa povolené `UO`/`LM` toho istého zápasu zachytia aj z inej sledovanej karty.
Iné obsahy, napr. `LSCBE`, sa neposielajú; meria sa len ich názov/počet.
Z REST sa číta iba natívna odpoveď `/rest/offer/v3/live/matches/{id}/patches` zvoleného zápasu.
Tlačidlo **Zrušiť testovacie zápasy** zruší oprávnenie na ďalší zber ich obsahov, nevymaže už uložený záznam.

Meracie správy majú vlastnú frontu, `seq` a `POST /ingest-measure`; nemenia LIVE `seq`, parser
ani scanner. Kumulatívny `heartbeat.measure` ide existujúcim heartbeat kanálom. Receiver
ho zlučuje maximom, nie súčtom. Medzera merania sa zaznamená ako `measure_lost`,
**nesmie zneplatniť LIVE**. Meranie prijíma iba aktuálnu inštanciu/kartu/generáciu.
Výstup je `GET /status` → `capacity.session` a `capacity.sources`.

## 3. Význam metrík a dôkazov

**Žiadané odbery ≠ prijaté aktualizácie ≠ úplná a overená snímka.**

| Metrika | Význam a hranica dôkazu |
|---|---|
| `matches` / report `discovered_matches` | Zápasy vybranej LIVE vetvy z LE; nie celá ponuka Tipsportu. |
| `loaded_matches` | Zápasy tejto LIVE vetvy s aspoň jedným cenovým výberom. Pri starom receiveri neznáme, nie odhad z `matches`. |
| `namespaces_active`, `namespaces_distinct` | Pozorované namespaces po kartách / zjednotené názvy; kumulatívne pozorovanie, nie počet práve otvorených socketov. Anonymné session/other nie sú jedinečné identity. |
| `join_requested` | Počet odoslaných žiadostí do miestnosti; nie potvrdenie prijatia ani úplnosti. Reload môže pridať opakovanú žiadosť. |
| `rooms_with_observed_updates` | Jedinečné per-zápasové namespaces s prijatou aplikačnou udalosťou. Samotné `40/…` ani odoslaný `JOIN_ROOM` nestačí. Aj skórová udalosť je aktivita, nie dôkaz kurzov všetkých trhov. |
| `distinct_match_rooms` | Počet ID z pozorovaných MID/LMSID/LMJPID/F_MATCH; nie počet úplných detailov. |
| `test_full` / `matches_with_full_snapshot` | Máme rozpoznanú LM snímku a jej bunky. Úplnosť platí iba pre obsah tejto odpovede, nie pre nenačítané záložky webu. |
| `test_current` / `matches_with_current_full_market` | Kontrolovaný interval bez známeho protidôkazu: aspoň dve snímky, žiadne neznáme UO ID, drift ani strata merania od prvej snímky. Online stav navyše potrebuje zapnuté meranie a CONNECTED vlastnej LIVE karty. Nie záruka budúcich zmien ani pravidiel vyhodnotenia. |
| `updates/s`, `UO/s` | Delta počítadiel / čas. LIVE aktualizácie patria vybranej vetve, UO zvoleným testovacím zápasom. Pokles počítadla sa označí ako reset, nie záporná rýchlosť. |
| `update_age`, `data_age` | Vek LE/LMEG aktualizácie / posledného rámca vrátane pingu; nie vek každého detailového kurzu. |
| `measure_lost`, `lost_versions` | Chýbajúce meracie seq / chýbajúce LIVE verzie. Report tú istú medzeru zo série a záznamu nesčíta dvakrát. |
| `drift_rate` | Nepokryté rozdiely / všetky rozdiely medzi susednými kontrolnými snímkami. Bez kontrolnej snímky alebo bez rozdielov je neznámy. Zmena a návrat medzi kontrolami môžu uniknúť. |
| `http_403`, `http_429`, `ws_refused` | Pozorované odmietnutia; dôvod test pozastaviť. Chyba handshaku môže byť zároveň `ws.errors`, metriky sa nemajú sčítať ako nezávislé udalosti. |
| `reconnects` | Indikátor `sum(max(0, ws.open - 1))` po kartách. `open` je pokus o vytvorenie WS, nie dôkaz úspešného upgradu; počíta aj reloady/ďalší socket. |
| RAM/CPU | RSS a CPU% z `ps`: Chrome súhrnne, receiver podľa procesu. Nie samostatný profil extension workera ani súkromná heap pamäť; CPU môže presiahnuť 100 % a RSS zdieľa stránky. |

Online stavy detailu: `NO_SNAPSHOT`, `FULL` (iba snímka), `CURRENT` (overený interval),
`INCOMPLETE` (UO obsahuje ID mimo prvej snímky), `DRIFT` (nepokrytý rozdiel).
Neskoršie UO nesmie spätne zakryť skorší drift; porovnávajú sa susedné snímky a iba UO
v príslušnom časovom intervale. Históriu driftu nezmaže návrat ceny na pôvodnú hodnotu.

Počty zápasov a vek dát v monitore sú **LIVE**, aj keď sa súčasne merajú predzápasové namespaces.
Pri samotnom `/kurzy` môžu byť nulové; predzápasové počty čítaj v bloku `prematch` odpovede `/status` alebo na `/prematch`.
PRE-MATCH zostáva `SNAPSHOT_ONLY`, `usable: false`; meranie to nemení.

## 4. Príprava jedného behu

Nainštaluj/obnov rozšírenie 0.4.2 podľa balíkového README a reštartuj receiver. V popupe
nechaj **auto-resync vypnutý**. Vyčleň karty na čítanie, nie karty s rozpracovaným tiketom.
Pred novou fázou vypni meranie, zruš testovacie ID, ukonči starý monitor/receiver cez Ctrl+C
a zatvor iba predchádzajúce meracie karty. Každá fáza má nový záznam; neappenduj iný beh.

Nasledujúce príkazy spúšťaj z koreňa projektu. V oboch termináloch nastav rovnaké `PHASE`:
`T1`, neskôr `T2`, `T3` alebo `T4`. Ak kontrola `test ! -e` neprejde, zvoľ nový názov fázy,
napr. `T1-opakovanie`; nemaž predchádzajúce výsledky.

**Terminál 1 – receiver so záznamom:**

```bash
source venv/bin/activate
PHASE=T1
test ! -e "/tmp/tipsport-${PHASE}-capture.jsonl" &&
python -m surebet.tipsport_feed.receiver --record "/tmp/tipsport-${PHASE}-capture.jsonl"
```

Odporúčané sprísnenie: pridaj `--extension-id` so skutočným 32-písmenovým ID z `chrome://extensions`.
Bez tejto voľby sa stále vyžaduje extension Origin a localhost Host, ale prijme sa ľubovoľné ID rozšírenia.

**Terminál 2 – monitor:**

```bash
source venv/bin/activate
PHASE=T1
test ! -e "/tmp/tipsport-${PHASE}-series.jsonl" &&
python -m surebet.tipsport_feed.monitor --phase "$PHASE" --out "/tmp/tipsport-${PHASE}-series.jsonl"
```

Otvor **http://127.0.0.1:8767/**. Receiver je na **http://127.0.0.1:8765/**.
Monitor vzorkuje každé dve sekundy, v pamäti drží 2000 vzoriek a grafy zobrazujú posledných 600;
JSONL uchová celý beh. Nedostupný receiver má `null` hodnoty. HTTP 403/429, odmietnutý WS
alebo tri nedostupné vzorky receivera rozsvietia banner. Rast RAM/CPU a opakované STALE/reconnecty
vyhodnocuj priebežne; nevymýšľa sa univerzálny bezpečný prah.

Chrome RAM/CPU zahŕňa všetky procesy so zhodou `Google Chrome`, aj iné otvorené okná.
Pre porovnanie fáz nemen bežnú prácu v ostatných kartách. `--receiver-pid` umožňuje presný výber
receivera a opakovateľné `--chrome-match` zmenu vzoru procesov; samotný vzor nemusí izolovať všetky renderery profilu.

## 5. Fázy v bežnom Chrome

| Fáza | Ručné kroky | Doba a čo zaznamenať |
|---|---|---|
| **T1 – jedna karta** | Otvor `/live`, zapni merací režim a raz obnov kartu. Neotváraj detaily. | 10–15 min. Počet LE zápasov a načítaných trhov, namespaces, žiadosti vs prijaté udalosti, rýchlosti a základ RAM/CPU. Alternatívny samostatný beh môže merať jednu športovú stránku `/kurzy/…`, ale jej LIVE počty budú nulové. |
| **T2 – dve až tri karty** | V novom behu otvor ručne dve odlišné stránky športov a prípadne `/live`; každú po zapnutí raz obnov. Žiadna automatická rotácia. | 15–20 min. Presné cesty a časy pridania kariet, unikátne ID miestností, opakované odbery, prírastok prijatých udalostí a prostriedkov oproti T1. |
| **T3 – detaily a úplnosť** | V novom behu otvor 1–3 LIVE detaily. Každý explicitne pridaj ako testovací zápas a raz obnov. Zaznamenaj názvy/počty natívnych tabuliek. Po pozorovaní raz postupne obnov každú kartu pre kontrolnú LM snímku. | 15–30 min medzi snímkami. Skontroluj UO pokrytie po tabuľkách, neznáme `oppId`, rozdiely kontrolných cien a časy reloadov. Rohy/handicap/polčas v snímke bez UO neznamenajú dokázanú kontinuitu. Ak natívna stránka LM odpoveď neposlala, výsledok je BEZ SNÍMKY, nie úspech. |
| **T4 – pasívna stabilita** | Nový beh s rovnakým, nezvyšovaným počtom kariet ako overený T2/T3. Testovacie ID zvoľ znova, získaj úvodné snímky a nechaj karty bez ďalších zásahov. | Niekoľko hodín podľa bežného používania. Rast RAM/CPU, výpadky, reset počítadiel, vek dát a chyby. Kontrolný reload na konci je prípustný iba bez odmietnutia/degradácie; jeho čas uveď v poznámkach. |

Fázu ihneď ukonči podľa pravidiel v sekcii 1, aj keď plánovaná doba ešte neuplynula.
Nesnaž sa dosiahnuť odmietnutie servera: T1–T4 nie sú hľadanie maximálnej záťaže.

## 6. Ukončenie a report

Vypni merací režim, nechaj dobehnúť fronty, potom ukonči monitor a receiver cez Ctrl+C.
V koreňovom adresári projektu vytvor Markdown a JSON report:

```bash
source venv/bin/activate
PHASE=T1
python -m surebet.tipsport_feed.capacity_report \
  --record "/tmp/tipsport-${PHASE}-capture.jsonl" \
  --series "/tmp/tipsport-${PHASE}-series.jsonl" \
  --phase "$PHASE" --out "/tmp/tipsport-${PHASE}-report.md" \
  --json "/tmp/tipsport-${PHASE}-report.json"
```

Report bez `--series` vie nezávisle rozobrať obsahy a sekvencie, ale nemá RAM/CPU ani kompletnú
časovú radu. „ÚPLNÁ – bez protidôkazu“ znamená iba porovnanie zachytených kontrolných snímok,
nie oprávnenie poslať nové trhy do scannera. Chýbajúci dôkaz sa uvádza ako neznámy.

K reportu prilož: fázu, začiatok/koniec, verziu rozšírenia a Chrome, cesty a počet kariet,
testovacie ID, časy manuálnych reloadov, stav auto-resync, neplánované navigácie/reštarty,
prvý výskyt chyby a dôvod ukončenia. Fázy s reštartom workera/receivera alebo prerušením merania
nepovažuj za dôkaz neprerušenej kontinuity; začni nový izolovaný beh.

## 7. Lokálne overenie

`python -m surebet.tests` zahŕňa `tests_capacity`, `tests_monitor`, `tests_capacity_report`.
`python -m surebet.tipsport_feed.e2e` spúšťa Chrome for Testing **iba proti localhost mocku**.
Syntetická fixture `live_detail_patches.json` zámerne mieša víťaza, rohy, handicap a polčas:
nie je to natívny dôkaz existencie takých tabuliek v jednom tenisovom zápase.

Overené 6. 11. 2026:

| Scenár | Pozorovaný výsledok |
|---|---|
| Offline sada | Prešla lokálne a na Pythone 3.11 aj 3.14. |
| Pôvodné LIVE a PRE-MATCH E2E | Prešli vrátane resyncu, súbehu kariet, navigácie a kontroly nepovolených obsahov. |
| Meranie pred zapnutím / po vypnutí | Pred zapnutím žiadne meracie správy; prepnutie cez skutočný popup overené. |
| Detail mocku | Štyri tabuľky, deväť buniek, osem aktívnych; obsahy iba vybraného ID a iba UO/LM. |
| Prijatia vs handshake | MID a LMSID majú prijaté udalosti; LMJPID iba handshake sa nepočíta ako aktualizovaná miestnosť. |
| Kontrolná snímka | Dve zmenené ceny, jedna pokrytá UO, jedna nepokrytá zmena rohov → DRIFT. |
| Chyby prístupu | HTTP 403 aj odmietnutý WS zaznamenané; žiadne obchádzanie. |
| Izolácia merania | Medzera meracieho seq nezneplatní potvrdený LIVE. |
| Hranice počtov a času | 205 namespaces sa neoreže na 200; neskoršie UO ani návrat ceny nezmažú skorší drift. |

Dokumenty a ukážkový report pod `docs/` čítaj z checkoutu alebo GitHubu. Panelový ZIP updater
adresár `docs/` nenasadzuje; nejde o runtime závislosť a aplikácia ani testy tieto reporty nečítajú.

[Ukážkový report z lokálneho mocku](tipsport-capacity-mock-report.md) dokumentuje jednu
funkčnú skúšku, nie meranie kapacity servera. Na skutočnom Tipsporte sa v tejto práci
T1–T4 nespúšťali automatizovane ani manuálne; reálne výsledky zatiaľ nie sú k dispozícii.

## 8. Čo rozhodnúť až po reálnych dátach

- Koľko odberov vzniká z jednej skutočnej športovej/detailovej stránky a koľko sa prekrýva.
- Či natívne UO/LM pokrývajú aj všetky zmeny vedľajších tabuliek, nielen hlavný výsledok.
- Význam nepodporovaných LM patchov, kontinuita detailu a správanie pri resete verzií.
- Stabilita po hodinách a rast prostriedkov pri nezmenenom počte kariet.
- Súlad s podmienkami a dostupnosť licencovaného/partnerského feedu.

Rotátor ani plošné pokrytie nenavrhuj z počtu JOIN_ROOM, z jedného tichého obdobia
alebo z úspešného mocku. Najprv vyhodnoť zachytené reálne intervaly a oprávnenie na ďalší zber.
