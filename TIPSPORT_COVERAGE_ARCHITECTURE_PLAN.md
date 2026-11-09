# Tipsport.sk – Full Coverage Odds Collection

> **Historický návrh pre stav rozšírenia 0.2.1, nie implementácia ani schválenie automatizovaného zberu.**
> Stavové tabuľky a otázky nižšie opisujú pôvodný audit. Aktuálne overené zistenia sú v
> [tipsport-observations.md](docs/tipsport-observations.md), najmä v zistení 47:
> natívny `LM {patch, version}` je potvrdený pre otvorený LIVE detail, vybraný LIVE prehľad
> po jeho zatvorení detailné kurzy neudržiaval a PRE-MATCH MID/ODDS ostáva pri nezmenených
> cenách nerozhodnutý. Tento návrh nepovoľuje rotátor, retenciu socketov, vlastné Tipsport
> požiadavky ani umelé subscriptions; tie sa neimplementovali.

## Kontext

Cieľ: zbierať **všetky** dostupné zápasy Tipsport.sk (LIVE aj PRE-MATCH) a pre každý zápas **úplný detail** (`eventTables` → `boxes` → `cells`, `eventId`, `oppId`, `odd`), udržiavať ho aktuálny, merať oddelene objavenie / úplnosť detailu / aktuálnosť a nič nestratiť (databáza aj pre trhy, ktoré scanner nevie interpretovať). Plánovač mení iba poradie a frekvenciu, nikdy nevynecháva zápas. Plán rozširuje `surebet/tipsport_feed` (rozšírenie → receiver → parser); existujúci LIVE feed, `PrematchFeed`, endpointy `/snapshot`, `/odds`, `/prematch`, `/prematch/snapshot`, `/catalog`, `/status` a všetky existujúce testy zostávajú bez zmeny kontraktu. Plán objektívne určuje, čo je s dnešnými rozhraniami a oprávnením nedosiahnuteľné (blokery), a kde by pomohol licencovaný feed.

Legenda: **[FAKT]** overené v kóde, dátach alebo reálnom zázname; **[FAKT-JS]** overené statickou analýzou verejného klientskeho JS Tipsportu (build `web/129`, 239 súborov z HAR `assets/tezt` a `assets/tipsport-premach`, 5. 11. 2026), na drôte nepozorované; **[MERANIE]** číslo zmerané pri tejto analýze; **[HYPOTÉZA]** neoverené, s experimentom v sekcii 8; **[MODEL]** odhad z uvedených predpokladov.

Zdroje (offline, bez požiadaviek na Tipsport): kód repozitára; balíkové fixtures; HAR v `assets/`; používateľove záznamy na tomto Macu `/tmp/tipsport-021-Fri Nov  6 09:44:03 CET 2026.jsonl` (6. 11., katalóg + 6 ponúk), `/tmp/tipsport-detail.jsonl` (detail MOUZ – G2 10× za 3 h 33 min), `/tmp/tipsport-live-capture-3.jsonl` (LIVE 30 min); PDF podmienok Tipsportu; dokumentácia PulseScore `https://api.pulsescore.net/api/tipsport/doc`.

---

## 1. Stav systému

| Komponent | Stav | Dôkaz |
|---|---|---|
| Rozšírenie MV3 0.2.1 | `chrome.debugger` + `Network.enable`/`getResponseBody`; auto-pripojenie `/live*`, `/kurzy*`; detail iba po výbere; bez limitu kariet; CDP buffer 100 MB/karta | `background.js:14-36`, `:224-234`, `:319-335` |
| Zachytávané REST | LIVE: `in-play/entities`, `in-play/event-groups/odds`, `event-groups/matches`; PRE-MATCH: `v6/sports`, `v1/matches/top`, `v2/offer`, `v3/matches/<id>` | `background.js:21-31` |
| Zachytávané WS | iba LIVE režim, iba `LE`/`LMEG`/`LEDC` a riadenie namespace `LE*`/`LMEG*`; v PRE-MATCH režime sa socket vôbec nesleduje | `background.js:32-33`, `:502-503`, `:538-542` |
| Receiver + hub | stdlib HTTP na 127.0.0.1:8765, protokol 2, izolácia karta/generácia, LIVE CONNECTED/STALE/DISCONNECTED, PRE-MATCH `SNAPSHOT_ONLY` | `receiver.py:708-782`, `hub.py:108-293` |
| LIVE parser | snapshot + JSON Patch, súvislé verzie, `socket_id`; `updated_at` = posledná zmena | `stream.py`, `feed.py` |
| PRE-MATCH parser | jednotky `top`/`offer`/`detail` nahrádzané celé; zahadzuje `countEventTables`, `eventTableGroups` a neznáme polia | `prematch.py:38-66`, `:164-177`, `:371-429` |
| Scanner | iba LIVE `h2h`/`h2h_regtime` cez `/snapshot` pri `usable` | `providers/tipsport_sk_live.py:39-119` |
| Perzistencia, história, metriky pokrytia, plánovač, vykonávateľ | neexistujú | `hub.py:62,176` (iba `--record`) |
| CI | `.github/workflows/ci.yml` na tejto vetve chýba | glob |

Konkrétne medzery voči cieľu:
1. Kanály detailových aktualizácií (`MID{id}sk`/`UO`, `LMJPID{id}sk`/`LM`) sa nezachytávajú.
2. `_parse_offer` kľúčuje jednotku `("offer", content_title, selected_tab, views, page, offset)` (`prematch.py:363`) a nová jednotka s rovnakým kľúčom nahradí starú (`prematch.py:61-65`). Klient pri „načítať ďalšie“ pošle väčší `limit` s `incrementalInfo` a server vráti `incrementalOffer: true` iba s prírastkom [FAKT-JS `MergeOfferContent.merge`]; prírastok by teda prepísal základnú jednotku [INFERENCIA; natívna inkrementálna odpoveď zatiaľ nezachytená].
3. Detail vzniká iba ručným otvorením a výberom karty; nič neplánuje pokrytie všetkých zápasov.

---

## 2. Zistenia o rozhraniach Tipsportu

### 2.1 Kanály

| Kanál | Rozsah | Trhy | Verzie / potvrdenie | Dnes | Dôkaz |
|---|---|---|---|---|---|
| REST `live/in-play/entities`, `live/in-play/event-groups/odds` (+ `?since=V`), WS `LEIsk`/`LMEGIsk` (`LE`, `LMEG`, `LEDC`) | všetky live zápasy | iba zoznamové typy: zjednotenie `eventGroupSelectors` (futbal 6 typov, tenis 5, basketbal 7; priemer 2,6 skupiny/zápas) | verziovaný JSON Patch | áno | fixtures [FAKT]; `?since=` variant [FAKT-JS `getLiveOffer…PatchesSince`] |
| REST `v3/live/matches/{id}/patches?withEventTables=true[&since=V]` + WS `LMJPID{id}sk` (`LM` patch wrapper, `LMRD` odstránený, `LMRL` reload) | 1 zápas na namespace | všetky `eventTables` (tenis 8736661: 14 tabuliek / 68 kurzov vs. 5 skupín / 10 kurzov v LMEG) | `{version,value}`, `{version,patch}`, prázdny `{version}` musí sedieť, inak reštart; holé operácie bez verzie [FAKT-JS reducer `patchedObjects`]; na drôte 0 udalostí za 31 s | nie | HAR tezt [FAKT] |
| LIVE multiview | **max. 2 live detaily na kartu** (`#matches=a,b`, okno ≥1344/1534 px) | – | – | – | [FAKT-JS `1kp8t979gl8j9.js`] |
| REST `v6/sports` | celý katalóg | – | – | áno | 6. 11.: **2 114 zápasov, 26 SUPERSPORT, 341 súťaží**; 5. 11.: 1 991 / 25 / 301 [MERANIE] |
| REST `POST v2/offer?limit=N` (+ `incrementalInfo` → `incrementalOffer`) | šport, súťaž, `/kurzy/dnes`, `/kurzy/zajtra`; ≤N zápasov | jedna záložka = jeden typ trhu, jedna čiara | žiadne | áno | hokej 6. 11.: 75 z 159, `nextPage: true` [MERANIE]; URL parameter `?limit=` stránky preberá klient (`t.limit&&(i.limit=parseInt(t.limit))`) [FAKT-JS `0q6cnpyihd2yu.js`] |
| REST `POST v2/matches {matches:[{id}]}` | viac zápasov podľa ID | zoznamový formát (náhrada riadku) | žiadne | nie | klient ním obnovuje TOP každých 10 s iba keď MID socket niektorého zápasu nie je pripojený a pri `MOTCH` [FAKT-JS]; telo odpovede nezachytené |
| REST `v3/matches/{id}?fromResults=&ticketBuilderId=` | 1 zápas | všetky tabuľky + `eventTableGroups` (čip `GROUP_ALL` „Všetko“ obsahuje ID všetkých tabuliek) | žiadne (bez verzie, hashu aj času) | iba vybraná karta | hádzaná 9 tab./40, MOUZ 16/116, `GROUP_ALL ⊆ eventTables` vo všetkých 3 vzorkách vrátane live [MERANIE] |
| WS `MID{id}sk` + odoslaný `JOIN_ROOM {"room":"ODDS"}` → `UO [{oppId, odd?}]`, `MOTCH` | 1 zápas na namespace; **všetky namespace stránky na jednom sockete** | klient aplikuje `UO` na riadky zoznamu **aj na všetky bunky detailových tabuliek** | žiadne verzie, `JOIN_ROOM` bez potvrdenia | nie | [FAKT-JS `useMatchUpdate`, `bindSocketIoActionMatch`]; HAR `/kurzy`: 13 namespace, hádzaná: 27 `JOIN_ROOM`; `UO` pre live 8737430: 2 rámce / 7 s, 18–20 položiek [FAKT] |
| Ostatné (`LMSID` skóre, `F_MATCH` fórum, `S…` relácia, `B`, `LEF`/`LMEGF` sledované zápasy) | – | nie kurzy alebo duplicitné | – | zahadzuje sa | [FAKT-JS `PrefixNamespaceEnum`] |

Pomenovanie namespace: prefix + (ID) + jazyk `sk`. `LEIsk` = `LEI` (LIVE_ENTITIES_IN_PLAY) + `sk`; tým sa rieši otvorená otázka „prípona Isk“ z known-issues [FAKT-JS].

### 2.2 Klientsky protokol (podstatné pre návrh)

- Jedna stránka = jeden `socket.io` Manager (`transports:["websocket"]`, `reconnectionDelay: 2000`); `activateSocketIo(ns, events)` po každom `connect` namespace odošle zadané udalosti (`JOIN_ROOM`) **bez ack callbacku** [FAKT-JS `2e2ut7h7u5gzz.js`]. Server prijatie do miestnosti nepotvrdzuje; `40/MID…` je iba potvrdenie pripojenia namespace. HAR `/kurzy`: všetky `40` prišli pred `JOIN_ROOM` a žiadny `43` ack neexistuje [FAKT].
- Po opätovnom pripojení klient pošle `JOIN_ROOM` znova, ale riadky ani detail z REST neobnoví (iba TOP polluje `v2/matches`) → aj oficiálny klient môže po výpadku ticho prísť o `UO` [INFERENCIA z kódu].
- `UO` bez `odd`: klient ho interpretuje ako `odd = 1`, `bettingEnabled/active = false` v zozname aj detaile; pri viacerých položkách pre ten istý `oppId` platí posledná [FAKT-JS]. Na drôte neoverené (E3).
- Miestnosti vznikajú iba pre **vykreslené** riadky: na `/kurzy` mali miestnosť TOP pozície 0–9 (+1), skryté 10–24 nie [FAKT HAR].
- Trasy: `/kurzy/dnes`, `/kurzy/zajtra`, `/kurzy/moj-vyber/*`, `/live/nasleduje`, `/live/kalendar` [FAKT-JS]. Konštanty: `TOP_MATCHES_POLLING_INTERVAL_MS 10000`, `LIVE_OVERVIEW_SOCKET_TIMEOUT_MS 45000`, `LIVE_MAX_TOTAL_MATCHES_COUNT 999`.
- Statická analýza platí pre build `web/129`; `har_audit --scan-js` (F3) zistí zmenu buildu.

### 2.3 Odpovede na otázky

1. **Úplné trhy viacerých zápasov jednou odpoveďou:** v klientskom kóde neexistuje. Úplné tabuľky vracia iba `v3/matches/{id}` a `v3/live/matches/{id}/patches` (jeden zápas). Hromadné odpovede (`v2/offer`, `v2/matches`, `matches/top`, LE/LMEG) majú iba zoznamový formát [FAKT-JS, zoznam všetkých `/rest/offer/` šablón]. Iné serverové endpointy sa nesmú skúšať (vlastné požiadavky sú zakázané).
2. **Detailné WS odbery:** PRE-MATCH = namespace `MID{id}sk` + miestnosť `ODDS` → absolútne kurzy podľa `oppId`, bez verzií a bez potvrdenia členstva; mnoho zápasov multiplexovaných na jednom sockete karty. LIVE = `LMJPID{id}sk` s verziovanými patchmi, ≤2 na kartu.
3. **Pokrýva `UO` všetky trhy?** Klient ním aktualizuje všetky bunky detailu, takže protokol je navrhnutý pre detailové príležitosti; pozorovaný live `UO` niesol 18–20 `oppId` pre zápas, ktorého riadok zobrazuje ≤3. Úplnosť na drôte pre PRE-MATCH je [HYPOTÉZA] → E2.
4. **Ekvivalent pre LIVE detail:** `LM` je verziovaný ekvivalent [FAKT-JS], nepozorovaný na drôte → E4. `MID`/`UO` funguje aj pre live zápasy [FAKT pre 8737430]; úplnosť voči `LM` → E6.

Jediná efektívna cesta: **jedna detailová snímka na zápas + multiplexované delty pre stovky zápasov na jednom spojení**. Bez potvrdenej úplnosti a kontinuity `UO` ostáva iba REST rotácia, ktorá kapacitne nestačí (B2).

### 2.4 Identita

- LIVE (`fixtures/live_capture_2026-11-05.jsonl`, 90 súvislých stavov LMEG, 89 s): 1 188 `oppId`, 559 `eventId`; žiadne `oppId` pod dvoma `(matchId, eventId)`, žiadne `eventId` v dvoch zápasoch [MERANIE].
- Všetkých 351 `replace …/info/oppId` v tom istom patchi nahradilo aj `eventId` (napr. nová čiara ASIAN_TOTAL): zmena čiary = nový trh a nové príležitosti, nie mutácia identity [MERANIE].
- PRE-MATCH fixtures (5 ponúk + TOP + detail): 423 `oppId`, 0 konfliktov; ponuka ↔ detail 8424987 a LMEG ↔ live detail 8736661 zhodné `oppId`/`eventId`/kurz [MERANIE].
- Zachovanie `oppId` pri prechode PRE-MATCH → LIVE: [HYPOTÉZA] → E10. `UO` nesie iba `oppId` v rámci namespace `MID{matchId}sk`.

### 2.5 Merania použité v kapacitnom modeli

| Veličina | Hodnota | Zdroj |
|---|---|---|
| Katalóg 6. 11. 09:47 | 2 114 zápasov; >75 zápasov má 7 športov (Futbal 1 076, Tenis 169, Hokej 159, Basketbal 139, Stolný tenis 99, Bojové športy 93, Americký futbal 79) | `/tmp/tipsport-021-…jsonl` |
| LIVE zápasy v ponuke | 111–168 | fixtures, záznam 3 |
| LE+LMEG | medián 2,06 správy/s, 9,6 KB/s (p95 10,6 KB/s), 95 operácií/s; 17–25 zmien príležitostí/s | záznam 3 (30 min), replay tezt |
| Detail (obsah / gzip) | live tenis 26,0 KB / 4,2 KB (16 %); hádzaná 26,7 KB; MOUZ 34,4 KB; gzip REST ponuky 9–16 % | HAR, záznamy |
| Tabuľky na zápas (`countEventTables`) | ešporty 9, volejbal 8, hokej 36 (max 69), snooker 16, bandy 1, TOP futbal 16–102, LIVE priemer 7,2 | ponuky 6. 11., fixtures |
| Bunky na tabuľku | 4,4–7,3 | 3 detaily |
| Zoznam ponuky | 1,4–1,7 KB na zápas | ponuky 6. 11. |
| Stabilita PRE-MATCH detailu | MOUZ (5 dní pred zápasom): 116 kurzov bez zmeny v 5 snímkach za 3 h 33 min | `/tmp/tipsport-detail.jsonl` |
| Plné načítanie stránky (studená cache) | 312–334 požiadaviek, 5,3–5,4 MB, z toho 19–25 REST | HAR |
| Parser | LIVE 4,9 ms/správa, `feed.snapshot()` 1,2 ms + `asdict` 2,9 ms pre 111 zápasov; PRE-MATCH ~760 B na príležitosť v dict podobe | tracemalloc, perf_counter |

### 2.6 Overenie postrehov

| # | Verdikt | Dôkaz | Zmena v pláne |
|---|---|---|---|
| 1 | správne | `JOIN_ROOM` bez ack; `40` predchádza `JOIN_ROOM`; devmock posiela `40/MID8424987sk,` bez JOIN (`devmock.py:100`) | stav namespace oddelený od členstva; členstvo dokazuje až `UO` (4.3) |
| 2 | čiastočne | klient build 129 interpretuje chýbajúci `odd` ako vypnutý; na drôte neoverené | uložiť surovo `odd_present=false`, ponechať posledný číselný kurz, odvodené `enabled=false` označiť „podľa klienta, neoverené“; E3 |
| 3 | správne | `UO` bez verzií, bez ack, klient stráca delty po výpadku | trieda `TRACKED` = neoverená kontinuita; kontrolné snímky, drift, brána G-UO; scanner iba po bráne a D2 (4.5) |
| 4 | správne | 26 × 5 % = 130 % | EDF s jednotným faktorom natiahnutia; podiely športov iba normalizované na reporting (5) |
| 5 | potvrdené na vzorkách, nie zaručené | 2.4 | zložený kľúč `(match_id, event_id, opp_id)`, tabuľka konfliktov (4.7) |
| 6 | správne | dnes neexistuje | inbox + jediný zapisovateľ + nemenné pohľady + vlákno SQLite (4.6) |
| 7 | správne | `countEventTables` chýba v detaile; `GROUP_ALL` je štrukturálny dôkaz | úplnosť = `GROUP_ALL ⊆ eventTables` + čistý parse; `countEventTables` iba negatívny signál |
| 8 | správne | popup, scanner a testy čítajú staré endpointy | žiadne presmerovanie ani odstránenie; dashboard aditívne na `/dashboard` |
| 9 | správne | – | F1–F2 bez WS hypotéz |
| 10 | správne | podmienky portálu bod 5 platia pre každého návštevníka | sekcia 3.1 |

---

## 3. Oprávnenie, blokery a alternatívy

### 3.1 Technická možnosť vs. oprávnenie

Podmienky (prečítané PDF, nie právne stanovisko): *Podmienky používania portálu Tipsport* (účinné 21. 1. 2021), „Obsah internetových stránok“ bod 5 – obsah nikto nesmie používať mimo rozhrania stránok bez výslovného písomného povolenia (platí pre **každého návštevníka**). *Všeobecné podmienky hazardných hier TIPSPORT SK* (účinné 28. 6. 2024), čl. 3 ods. 4 – zákaz komerčného využitia účtu a „nežiaduceho extrahovania“ dát dostupných po prihlásení (screen/web scraping). `robots.txt` nie je súhlas. Neprihlásený profil je iba technická izolácia relácie; **oprávnenie nevytvára**.

| Režim | Technicky | Oprávnenie | Prevádzkové riziko |
|---|---|---|---|
| M0 pasívne čítanie stránok, ktoré otvorí používateľ (dnes) | overené | bez výslovného povolenia | obmedzenie účtu |
| M1 M0 + preposielanie `UO`/`LM` | uskutočniteľné bez vlastných požiadaviek | ako M0 | ako M0 |
| M2 asistovaná navigácia (každú spustí používateľ) | uskutočniteľné | ako M0, väčší objem | stredné |
| M3 autonómna navigácia kariet (rozšírenie podľa časovača) | uskutočniteľné cez `chrome.tabs.update` | vyžaduje písomné povolenie; dnes v rozpore s `AGENTS.md` | najvyššie |
| M4 licencovaný feed | podľa dodávateľa | zmluvou | nízke |

### 3.2 Blokery

| ID | Typ | Blokér | Čo ho rieši |
|---|---|---|---|
| B1 | právny/prevádzkový | Úplné pokrytie vyžaduje objem M2/M3; výslovné povolenie chýba | písomný súhlas Tipsportu (D7) alebo M4 |
| B2 | technický | PRE-MATCH aktuálnosť iba cez REST: dopyt ~2 500 detailov/h [MODEL, 7] vs. strop 480/h (2 autonómne karty) → faktor 5,2; zápasy do 1 h dostanú detail najviac raz za ~26 min | delta kanál `UO` (G-UO) alebo M4 |
| B3 | technický | Kontinuita a úplnosť `UO` nie sú preukázateľné protokolom (bez verzií, bez ack); preukázať ich možno iba štatisticky driftom | brána G-UO; nikdy trieda `CONFIRMED` |
| B4 | technický | LIVE detail všetkých ~150 live zápasov: 1 namespace na zápas, ≤2 na kartu → ~75 kariet; REST rotácia pri SLA 30 s = 18 000 detailov/h | E6 (`UO` pre live na kotviacich stránkach, iba neoverená trieda) alebo M4 |
| B5 | technický | Kapacita kotiev nepreukázaná: koľko zápasov zobrazí `/kurzy/dnes?limit=N`, koľko namespace znesie socket | E1, E7, E8; pri zlyhaní až ~30 kariet (75 zápasov/stránku) |
| B6 | prevádzkový | Chrome: zahodenie kariet na pozadí (Memory Saver), RAM stránok so stovkami riadkov | E8; `autoDiscardable: false` (F4) |
| B7 | kapacitný | Prvé úplné prejdenie 2 114 detailov: asistovane ≥17,6 h nepretržitého klikania; autonómne pri 480/h ~4,4 h | D1 + B1 |

**Záver:** so súčasnými rozhraniami a bez povolenej autonómnej navigácie **nie je 100 % pokrytie detailov s priebežnou aktuálnosťou dosiahnuteľné**. Dosiahnuteľné je: 100 % objavených zápasov (katalóg + zoznamy), 100 % LIVE zoznamových trhov `CONFIRMED`, ≤2–4 LIVE detaily `CONFIRMED` (po G-LM) a úplné detaily PRE-MATCH v tempe vykonávateľa. Ak prejdú E1+E2, G-UO a D1 povolí autonómny režim, PRE-MATCH detaily celého katalógu sú dosiahnuteľné za ~6,6 h a udržateľné cez `UO` v triede `TRACKED` pri ~160 detailoch/h; LIVE detail všetkých zápasov ostáva blokovaný (B4) mimo M4.

### 3.3 Licencované zdroje

| Zdroj | Pokrytie | Aktualizácie | Stav overenia |
|---|---|---|---|
| Tipsport Partner (`partner.tipsport.cz`) | podľa recenzie tretej strany „XML feedy“ a „API na žiadosť“ | neznáme | obsah, trhy, LIVE, .sk verzia a povolené použitie (pravdepodobne propagácia) neoverené → písomná žiadosť (D7) |
| PulseScore Tipsport API | podľa dokumentácie 21 športov „full market coverage“, PRE-MATCH HTTP, LIVE HTTP + WS push ~1 s (PRO 1 spojenie, MAX 3, ULTRA 6; WS na šport), výsledky s vyrovnaním | PRE-MATCH polling, LIVE push | kurzy **Tipsport.cz** (projekt ich už používa ako `TipsportCZ`, `providers/pulsescore.py:1-11`); zhoda s .sk neoverená (E13); oprávnenie PulseScore k dátam neoverené |

M4 by riešil B2, B4, B5, B6, B7 (pre CZ kurzy); B1 závisí od zmluvy.

---

## 4. Cieľová architektúra

```mermaid
flowchart LR
  subgraph Chrome["Samostatný profil Chrome"]
    LT["/live: LE/LMEG"]
    AN["Kotvy /kurzy/dnes, /kurzy/zajtra: MID/UO"]
    LD["LIVE multiview: ≤2× LMJPID/LM"]
    EX["Vykonávateľ: detail/list ciele"]
    UX["Bežné prezeranie"]
    EXT["Rozšírenie 0.3: pasívne CDP"]
  end
  LT & AN & LD & EX & UX --> EXT
  EXT -->|POST /ingest protokol 2| HUB["hub.FeedReceiver"]
  HUB --> LR["LiveReceiver"] & PF["PrematchFeed"] & RT["RoomTracker"] & LDE["LiveDetailEngine"]
  HUB -->|inbox udalostí| ST["OddsStore"]
  LR & RT & LDE -->|inbox / revízie| ST
  ST --> SQL[("SQLite: stav, história, surové REST")]
  ST --> SCH["Plánovač EDF"]
  ST --> API["/api/v1 + /dashboard"]
  SCH -->|claim| EXT
  LR -->|/snapshot bez zmeny| SCN["Scanner LIVE"]
  ST -->|/scanner/prematch iba po G-UO a D2| SCP["TipsportSKPrematch"]
```

Karty v cieľovom stave (po E1/E2): `/live` 1; kotvy `/kurzy/dnes?limit=N` a `/kurzy/zajtra?limit=N` 2 (+ ≤4 stránky veľkých športov, ak kotvy nepokryjú horizont >48 h); LIVE multiview 1 (2 zápasy); vykonávateľ 1–2. Spolu 5–10 (`MAX_TRACKED_TABS = 10`). Bez brán: `/live` + vykonávateľ.

### 4.1 Model pokrytia zápasu (tri nezávislé dimenzie)

- **Objavenie:** `announced` = Σ `count` SUPERSPORT z posledného katalógu (pomocný menovateľ, sémantika `count` nie je potvrdená); `identified` = zápasy s ID z akejkoľvek odpovede alebo streamu; pokrytie objavenia aj po uzloch katalógu (`identified` v súťaži vs. jej `count`).
- **Detail** (`detail_status`): `NONE` (žiadna detailová snímka); `COMPLETE` (posledná detailová snímka: všetky bunky sparsované, skupina `GROUP_ALL` existuje a všetky jej `tableIds` sú v `eventTables`, od snímky neprišiel `UO` pre neznámy `oppId` ani `MOTCH`, a `countEventTables` – ak je známy – nie je väčší než počet tabuliek); `INCOMPLETE` s dôvodmi `group_all_missing_tables` | `count_shortfall` (pomocný signál) | `orphan_updates` | `offer_type_changed` | `parse_rejected`; `UNVERIFIABLE` (bez skupiny `GROUP_ALL`). Pre LIVE platí to isté nad `LM` hodnotou alebo REST snímkou live detailu. Rovnosť s `countEventTables` nikdy nie je dôkaz úplnosti.
- **Aktuálnosť** (`currency`): `PROVEN_CURRENT` (všetky známe príležitosti `CONFIRMED`); `WITHIN_SLA` (všetky v triede `CONFIRMED`/`TRACKED`/`SNAPSHOT`); `STALE` (≥1 v triede `AGED`/`STALE`); `NO_ODDS`.

### 4.2 Triedy aktuálnosti väzby (príležitosť × druh kanála)

| Trieda | Podmienka | Vek pre SLA |
|---|---|---|
| `CONFIRMED` | verziovaný stream v stave CONNECTED (`live_list`; `live_detail` po G-LM) a príležitosť je v jeho aktuálnom stave | `now − confirmed_at` kanála |
| `TRACKED` | PRE-MATCH (alebo LIVE po G-UOLIVE) snímka S + miestnosť podľa 4.3 s `member_since ≤ S.started_at`, nepretržite `CONNECTED` od `member_since`, posledný rámec socketu ≤45 s, zápas PRE-MATCH ešte nezačal | pred G-UO: `now − S.observed_at`; po G-UO: `now − last_frame_at` socketu |
| `SNAPSHOT` | REST hodnota (aj s aplikovanými `UO` mimo podmienky `TRACKED`), vek ≤ SLA | `now − S.observed_at` |
| `AGED` | `TRACKED`/`SNAPSHOT` s vekom > SLA | – |
| `STALE` | stream stratil kontinuitu/kontakt; PRE-MATCH hodnota po `start_at`; zápas `ENDED`/`LMRD`; väzba obnovená z SQLite po reštarte | – |
| `UNKNOWN` | `UO` bez `odd` po vyvrátení sémantiky v E3 | – |

Pravidlá: aktuálnosť určuje **iba vlastný kanál**; ping ani rámec iného kanála ju neomladí. REST snímka nezastará zatvorením karty (platí jej čas), iba vekom. Novšia snímka toho istého druhu kanála nahradí staršiu väzbu. Efektívna hodnota príležitosti: najvyššia trieda (`CONFIRMED > TRACKED > SNAPSHOT > AGED > STALE > UNKNOWN`), pri zhode najnovší `observed_at`; dve `CONFIRMED` s rôznym kurzom → `conflict = true`, použije sa novšia. Zobrazujú sa tri časy: `observed_at` (posledné potvrdenie hodnoty kanálom), `changed_at` (posledná zmena), `fresh_as_of` (aktuálnosť zdroja).

SLA (konštanty `FRESHNESS_SLA_SEC`, prepísateľné D6): LIVE 30; PRE-MATCH podľa času do začiatku ≤1 h 300, ≤6 h 900, ≤24 h 3 600, ≤72 h 10 800, >72 h 43 200.

### 4.3 Miestnosti `MID{id}sk`: stavový automat (`rooms.py`)

Stav na `(socket_id, match_id)`: `ns_state ∈ {CONNECTED, CLOSED}`, `ns_session` (čítač), `ns_connected_at`, `join_requested_at`, `member_since`, `last_uo_at`, `uo_frames`, `closed_reason`. Udalosti a prechody:

| Udalosť (od rozšírenia) | Účinok |
|---|---|
| prijatý `40/MID{id}sk` (`ws_ns`) | `ns_state=CONNECTED`, `ns_session+=1`, `join_requested_at=None`, `member_since=None`; **nie je to členstvo** |
| odoslaný `JOIN_ROOM {"room":"ODDS"}` (`ws_room_join`) | ak `CONNECTED` v aktuálnej relácii: `join_requested_at=at`; inak počítadlo `join_without_ns` |
| prijatý `UO` (`ws_event`) | ak `CONNECTED` a `join_requested_at` nastavené: pri prvom `member_since=at`; uloží delty; inak počítadlo `uo_unexpected` (delty sa zobrazia, členstvo nevznikne) |
| `41`/`44` v ľubovoľnom smere, `LEAVE_ROOM`, `ws_closed`, `ws_error`, nový socket, `transport_gap`, `detached`, strata kontaktu karty | `CLOSED`, `member_since=None` |
| `MOTCH` | `offer_type_changed_at=at` → detail `INCOMPLETE(offer_type_changed)` |

Delty: `{opp_id: (odd | None, odd_present, received_at)}`, posledná hodnota na `oppId`. `oppId` sa rieši iba v zápase namespace; neznámy → `orphan_updates` a re-detail; `oppId` známy pod iným zápasom → zápis do `identity_conflicts`, delta sa ignoruje. Aplikácia na snímku S: platí posledná delta s `received_at ≥ S.started_at`, inak hodnota S. `UO` bez `odd`: uloží `odd_present=false`, ponechá posledný číselný kurz, `enabled=false` s príznakom `enabled_source="uo_missing_odd"` (sémantika podľa klienta, E3).

### 4.4 LIVE detail (`live_detail.py`)

`LiveDetailEngine(match_id)` na zdroj karty: REST `matchPatches.patches` spracuje ako postupnosť (prvá `value`, ďalšie `patch` s verziou +1; iný tvar alebo medzera → STALE), WS `LM` podľa pravidiel klienta (patch `v=aktuálna+1` aplikuje, `v≤aktuálna` ignoruje, prázdny `{version}` musí sa rovnať aktuálnej, inak STALE; holá operácia bez verzie → STALE a počítadlo `bare_ops`), `LMRL` → STALE do novej REST snímky, `LMRD` → STALE a `phase=ENDED`. CONNECTED iba po snímke a prvej nadväzujúcej udalosti na aktuálnom `socket_id` a namespace `CONNECTED`. Tabuľky normalizuje `prematch.parse_event_tables`. Pingy LE/LMEG ho nepotvrdzujú.

### 4.5 Kontrolné snímky, drift a brána G-UO

- Každá nová detailová snímka C zápasu, ktorý má `UO` delty od predchádzajúcej snímky S, je **kontrola**: predikcia P = S + delty s `received_at ∈ [S.started_at, C.started_at)`; príležitosti s deltou v `[C.started_at, C.received_at]` sa vylúčia.
- Nezhody: `missed_change` (C ≠ P a v okne neprišla delta), `semantic` (delta bez `odd`, ale C `active=true` s kurzom), `new_opp`, `removed_opp`. Zápis do `drift_checks`.
- Brána G-UO prejde, keď pri `UO_GATE_MIN_CONTROLS = 100` kontrolách z `UO_GATE_MIN_MATCHES = 30` zápasov, `UO_GATE_MIN_SPORTS = 3` športov a rozpätí `UO_GATE_MIN_SPAN_H = 6` je `missed_change = 0` a `semantic = 0`. Stav sa ukladá do `meta.uo_gate` (`NOT_EVALUATED` | `PASSED:<ts>` | `FAILED:<ts>:<dôvod>`). Po prejdení každá nezhoda → `FAILED`, všetky `TRACKED` sa správajú ako `SNAPSHOT` a dashboard zobrazí poplach; opätovné odomknutie iba ručným resetom v dashboarde (nový zber).
- Scanner môže PRE-MATCH kurzy použiť iba ak `uo_gate = PASSED`, rozhodnutie D2 = áno, príležitosť `TRACKED` a trh `VERIFIED` (F7).

### 4.6 Store, synchronizácia a vlákna

- **Inbox:** hub a enginy posielajú nemenné udalosti do `queue.SimpleQueue` (neblokuje, bezpečné medzi vláknami): `RawRestObserved`, `PrematchUnitObserved`, `LiveChangesObserved`, `SourceOpened`, `SourceClosed`, `SourceInvalidated`; v F4 `RoomEvent`, `LiveDetailObserved`. Jednotky sa odovzdávajú pri prijatí, takže ich neodstráni ani rýchla navigácia či zánik generácie medzi tickmi (bod „nič sa nesmie stratiť“).
- **Jediný zapisovateľ:** vlákno `store-sync` každú 1,0 s vyprázdni inbox, stiahne LIVE stavy s novou revíziou a publikuje nový `StoreView`. Nikto iný store nemení.
- **Nemenné pohľady:** `MatchRecord`/`MarketRecord`/`SelectionRecord`/`Binding` sú `frozen` dataclasses so `__slots__`, mapy cez `types.MappingProxyType`; zmena kopíruje iba cestu zápas → trh → príležitosť (zdieľanie nezmenených častí). `OddsStore.view()` vracia referenciu pod krátkym `threading.Lock`; HTTP vlákna čítajú iba pohľad.
- **SQLite:** `store-sync` vytvorí `PersistBatch` a odovzdá ho `Persistence.submit()` (fronta max. 1 000 dávok; plná → čaká ≤2 s, potom zahodí, zvýši `dropped_batches` a stav `DEGRADED`). Vlákno `sqlite-writer` vlastní jediné zapisovacie spojenie, každú dávku zapíše v jednej transakcii (`BEGIN IMMEDIATE … COMMIT`), WAL. Chyba SQLite → stav `ERROR`, ďalšie dávky sa počítajú ako zahodené, receiver beží. Čítanie histórie: nové spojenie `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)` na požiadavku. Obnova zo SQLite prebehne pred spustením HTTP servera.

### 4.7 Databáza (identita a nič sa nestratí)

```sql
PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS catalog_nodes(node_type TEXT, node_id INTEGER, title TEXT, url TEXT, count INTEGER, parents_json TEXT, extra_json TEXT, first_seen_at REAL, last_seen_at REAL, PRIMARY KEY(node_type, node_id));
CREATE TABLE IF NOT EXISTS matches(match_id INTEGER PRIMARY KEY, json TEXT NOT NULL, phase TEXT, start_at REAL, super_sport_id INTEGER, detail_status TEXT, first_seen_at REAL, last_seen_at REAL);
CREATE TABLE IF NOT EXISTS markets(match_id INTEGER, event_id INTEGER, json TEXT NOT NULL, first_seen_at REAL, last_seen_at REAL, removed_at REAL, PRIMARY KEY(match_id, event_id));
CREATE TABLE IF NOT EXISTS selections(match_id INTEGER, event_id INTEGER, opp_id INTEGER, json TEXT NOT NULL, first_seen_at REAL, last_seen_at REAL, removed_at REAL, PRIMARY KEY(match_id, event_id, opp_id));
CREATE INDEX IF NOT EXISTS selections_opp ON selections(opp_id);
CREATE TABLE IF NOT EXISTS bindings(match_id INTEGER, event_id INTEGER, opp_id INTEGER, channel_kind TEXT, channel_id TEXT, odd REAL, odd_present INTEGER, enabled INTEGER, version INTEGER, observed_at REAL, changed_at REAL, fresh_as_of REAL, PRIMARY KEY(match_id, event_id, opp_id, channel_kind));
CREATE TABLE IF NOT EXISTS odds_history(at REAL NOT NULL, match_id INTEGER, event_id INTEGER, opp_id INTEGER, channel_kind TEXT, odd REAL, odd_present INTEGER, enabled INTEGER, version INTEGER, change TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS odds_history_match ON odds_history(match_id, at);
CREATE INDEX IF NOT EXISTS odds_history_opp ON odds_history(opp_id, at);
CREATE TABLE IF NOT EXISTS identity_conflicts(opp_id INTEGER, known_match_id INTEGER, known_event_id INTEGER, seen_match_id INTEGER, seen_event_id INTEGER, channel_kind TEXT, seen_at REAL);
CREATE TABLE IF NOT EXISTS detail_snapshots(match_id INTEGER, captured_at REAL, started_at REAL, endpoint TEXT, tables INTEGER, selections INTEGER, group_all_ok INTEGER, count_event_tables INTEGER, status TEXT, reasons_json TEXT);
CREATE TABLE IF NOT EXISTS drift_checks(match_id INTEGER, at REAL, compared INTEGER, missed INTEGER, semantic INTEGER, new_opps INTEGER, removed_opps INTEGER, details_json TEXT);
CREATE TABLE IF NOT EXISTS raw_responses(sha256 TEXT PRIMARY KEY, first_at REAL, last_at REAL, endpoint TEXT, request_path TEXT, body_zlib BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS coverage_samples(at REAL PRIMARY KEY, json TEXT NOT NULL);
```

`meta.schema_version = "1"`. `odds_history.change ∈ {added, changed, removed, enabled, disabled}`; prvé pozorovanie príležitosti v kanáli zapíše `added`. `channel_kind ∈ {live_list, live_detail, prematch_rest, prematch_room, persisted}`. Všetky polia z odpovedí, ktoré parser nemapuje, sú v `json` (`extra`). Surové REST telá (zlib, deduplikované SHA-256) umožnia neskoršie prepočítanie. Pri `identity_conflicts` ostávajú oba riadky (zložený kľúč), príležitosti sa vylúčia z metrík aktuálnosti a zo scannera.

---

## 5. Plánovač úplného pokrytia (`scheduler.py`, čistá funkcia)

- **Vesmír úloh:** každý identifikovaný neukončený zápas má úlohu `detail` (aj LIVE); zápasy s `TRACKED` väzbami dostávajú `control`; uzly katalógu úlohu `list`. Nič sa nevyraďuje; chýbajúca URL → stav `unreachable` s dôvodom „chýba URL“ (URL sa berie výhradne z dát, nikdy sa neskladá).
- **Interval:** `TTL(m)` = SLA podľa 4.2 pre zápasy bez `TRACKED` väzieb a pre `TRACKED` pred G-UO (ich obnovy sú zároveň kontrolami pre bránu); pre `TRACKED` po G-UO `TRACKED_REFRESH_SEC = 86 400` (+ okamžitý re-detail pri `orphan_updates` alebo `MOTCH`); pre LIVE bez `LM` `LIVE_DETAIL_TTL_SEC = 600`; LIVE s `LM CONFIRMED` bez REST úlohy. Faktory (ohraničené, nikdy nevylúčia): TOP 0,5; zápas s `VERIFIED` trhom 0,75; inak 1,0; aktivita >10 zmien/h ×0,5; 0 zmien v posledných 3 snímkach ×2; súčin orezaný na [0,25; 4].
- **List úlohy:** SUPERSPORT s `count ≤ 75` → jeho URL; väčší šport → jeho COMPETITION uzly s `count ≤ 75`; súťaž >75 → URL s `?limit=<count zaokrúhlený nahor na 75>` iba ak E7 potvrdí parameter, inak príznak `needs_load_more` (asistovane). `DISCOVERY_TTL_SEC = 21 600`. Kotvy `/kurzy/dnes`, `/kurzy/zajtra` sú trvalé karty, nie úlohy.
- **Rozvrh:** dopyt `D = Σ_detail 3600/TTL(m) + Σ_list 3600/DISCOVERY_TTL_SEC + CONTROL_PER_HOUR` (úloh/h), kapacita `C` (úspešné ciele/h: nastavený rozpočet vykonávateľa × miera úspechu za 1 h; bez vykonávateľa pozorované prirodzené detaily/h). Natiahnutie `s = max(1, D/C)`. Termín `deadline(m) = (last_detail_at alebo identified_at) + TTL(m)·s`; nikdy nezískaný detail má termín `identified_at`; list úloha `last_list_at + DISCOVERY_TTL_SEC·s`. Výber **EDF** (najskorší termín), pri zhode vyšší faktor hodnoty. Pri `s ≥ D/C` je využitie ≤1, takže EDF splní všetky termíny a každý zápas dostane detail najneskôr `last + TTL·s` – žiadny šport nemôže vyhladovieť a nie sú potrebné kvóty. Podiely športov (`D_s/D` a obslúžené `served_s/Σ served`) sa iba zobrazujú.
- **Výstup** `plan(view, state, config, now) -> SchedulerPlan`: `queue` (prvých 200 cieľov s rozpisom), `demand_per_hour`, `capacity_per_hour`, `stretch`, `backlog_never_detailed`, `eta_first_pass_h = backlog / (C − D_refresh)` (`None` = nedosiahnuteľné, ak `C ≤ D_refresh`; `D_refresh` = dopyt už získaných), `eta_full_cycle_h = N/C`, `capacity_gap_per_hour = max(0, D − C)`, `per_sport`.
- **Kontroly:** po G-UO `CONTROL_PER_HOUR = 20` kontrolných cieľov (pred G-UO 0, kontrolami sú bežné obnovy); každých `3600/CONTROL_PER_HOUR` s vznikne jeden cieľ s termínom = čas vzniku pre zápas s najdlhším časom od poslednej kontroly, vážený počtom `UO`.
- **Pauza (`CollectionGuard`, F6):** HTTP 401/403/429 na kurzovom REST, `page_load` ≥400 → okamžite `PAUSED`; ≥3 odpovede ≥500 alebo ≥3 `ws_error`/`44` za 10 min → `PAUSED`; obnova iba ručne. V pauze žiadne claimy a rozšírenie potlačí auto-resync.

---

## 6. Dashboard (localhost)

Statické súbory `surebet/tipsport_feed/dashboard/{index.html, app.js, app.css}` servované receiverom (zdieľa pamäť so store; Flask panel beží na serveri a receiver na Macu nevidí). Vanilla ES moduly, bez CDN, CSP `default-src 'self'`, hash routing, polling prehľadu 2 s, zoznamov 5 s. `/odds`, `/prematch` a ostatné existujúce stránky ostávajú bez zmeny; `/` dostane iba odkaz na `/dashboard`.

| Pohľad | Obsah |
|---|---|
| `#/prehlad` | objavené športy/súťaže/zápasy (`announced` vs. `identified`), LIVE/PRE-MATCH, trhy, príležitosti podľa triedy, lievik pokrytia, aktuálnosť, kapacitný súhrn, kanály a posledná úspešná aktualizácia podľa druhu, priepustnosť (1 a 15 min), stav zberu a perzistencie, stav brán G-UO/G-LM |
| `#/pokrytie` | päť explicitných množín s počtom a odkazom: **bez detailu** (`NONE`), **úplný detail** (`COMPLETE`), **neúplný detail** (`INCOMPLETE`, zvlášť `UNVERIFIABLE`, s dôvodmi), **aktuálne** (`PROVEN_CURRENT` a `WITHIN_SLA` zvlášť), **zastarané** (`STALE`); rozpad po športoch, času do začiatku a uzloch katalógu; panel kapacity: `D`, `C`, `s`, backlog, ETA prvého prejdenia, ETA cyklu, deficit/h, podiely športov |
| `#/zapasy?set=&sport=&phase=&q=` | stránkovaný zoznam (≤200) |
| `#/strom` | šport → súťaž → zápas s počtami |
| `#/zapas/<id>` | trhy podľa tabuľky/boxu a čipov `eventTableGroups`, bunky: kurz, `enabled`, `odd_present`, trieda, kanál, verzia, tri časy, konflikt, história (50 zmien), log detailových snímok, kontroly driftu, identitné konflikty, „význam neoverený“ pri nemapovaných trhoch |
| `#/monitoring` | karty/generácie/fronty, LE/LMEG, miestnosti (podľa stavu, `join_without_ns`, `uo_unexpected`, `orphan_updates`), LIVE detaily, chyby, inbox, fronta SQLite, zahodené dávky |
| `#/plan` | fronta s rozpisom, stav vykonávateľa, Pozastaviť/Obnoviť (F6) |

Pravidlo: pomer sa zobrazí iba pri známom a konzistentnom menovateli, inak „neznáme“ s dôvodom; odhad sa nikdy nezobrazí ako 100 %.

---

## 7. Kapacitný model (celý katalóg)

Predpoklady [MODEL]: priemer 15 / 30 / 50 tabuliek na PRE-MATCH zápas (nízky/stredný/vysoký), 5,5 bunky na tabuľku → 83 / 165 / 275 príležitostí; detail ≈ max(25 KB, 2,2 KB × tabuľky), gzip 15 %; rozdelenie začiatkov 3 % ≤1 h, 12 % 1–6 h, 21 % 6–24 h, 33 % 24–72 h, 31 % >72 h; nové zápasy ~22/h (katalóg sa obmení za ~4 dni); osirelé re-detaily ≤30/h; vykonávateľ autonómne 240 navigácií/h/karta, asistovane 30–120/h. Dashboard tieto hodnoty nahradí skutočnými.

| Veličina (2 114 PRE + ~150 LIVE) | Iba REST | REST + `UO` kotvy (po E1, E2) | Licencovaný feed (PulseScore, CZ) |
|---|---|---|---|
| Príležitosti v store | 175 k / 350 k / 580 k PRE + ~15 k LIVE | rovnako | podľa feedu |
| Prvé získanie detailov | 2 114 | 2 114 | 0 |
| Ustálený dopyt detailov | ~2 500/h (≤1 h: 756, 1–6 h: 1 016, 6–24 h: 444, 24–72 h: 233, >72 h: 55) | po G-UO ~160/h (nové 22 + kontroly 20 + osirelé ≤30 + denná obnova 2 114/24 ≈ 88); pred G-UO ako iba REST | 0 |
| Natiahnutie pri 2 autonómnych kartách (480/h) | s ≈ 5,2 – SLA nesplnené | s = 1 | – |
| Prvé prejdenie | ~4,4 h (bez SLA); asistovane ≥17,6 h | 2 114 / (480 − 160) ≈ 6,6 h; asistovane pri 120/h nedosiahnuteľné (`C < D_refresh`) | ~71 požiadaviek na celý PRE-MATCH (30 zápasov/strana, 1 req/s) |
| Prenos na prejdenie | detaily ~21 MB gzip + vedľajšie REST; plné načítanie stránky 0,4–11 GB podľa cache (E9) | rovnako raz, potom ~160 detailov/h | podľa plánu |
| Odbery | 0 `MID` | ~2 114 `MID` namespace v 2–6 kartách, 1 socket/karta | 1–6 WS (LIVE, na šport) |
| LIVE detail | rotácia nesplní 30 s (B4) | ≤2 `LM CONFIRMED` na kartu + `UO` pre live (E6, neoverené) | push ~1 s (CZ) |
| Pamäť store | ~250 B na príležitosť → 45–150 MB [MODEL] | rovnako | rovnako |
| SQLite história | LIVE zoznam 1,5–2,2 M riadkov/deň ≈ 100–150 MB/deň + PRE (neznáme) | + `UO` (neznáme, E2 zmeria) | podľa feedu |
| Rast na 5 000 zápasov | ~5 900 detailov/h | ~380/h, kotvy 4–10 kariet | – |

Skutočné úzke miesto: **jeden detail = jedno načítanie stránky** (bez multi-match endpointu) a **neoverená kontinuita jediného delta kanála**; ďalej limit 2 LIVE detailov na kartu a oprávnenie. Receiver (CPU ~1–2 % jadra, desiatky až nízke stovky MB), sieť (~10 KB/s LIVE) a SQLite nie sú limitom.

---

## 8. Experimenty a brány

Všetky v bežnom Chrome, samostatný profil, manuálna navigácia; záznam DevTools „Save all as HAR with content“ do `assets/` (ignorované, obsahuje cookies, nikdy necommitovať) a súčasne `receiver --record /tmp/<názov>.jsonl`. Analýza `python -m surebet.tipsport_feed.har_audit`. Výsledky ako zistenia 36+ v `docs/tipsport-observations.md` (fakt/hypotéza, čísla, dopad), úprava `tipsport-known-issues.md`.

| ID | Postup | Kritérium | Brána / dopad |
|---|---|---|---|
| E1 | `/kurzy/dnes?limit=1000` (a bez parametra + „načítať ďalšie“ do konca), 15 min | odpoveď obsahuje všetky dnešné zápasy (≈ súčet počtov), `JOIN_ROOM` pre ≥95 % riadkov, žiadne `44`, zahrnuté aj live zápasy | G-ANCHOR |
| E2 | kotva z E1 + v druhej karte postupne detaily 5 zápasov so začiatkom do 2 h; 60 min; na konci Cmd+R každého detailu | v ≥3 zápasoch každá príležitosť zmenená medzi prvou a poslednou snímkou má `UO` v okne (drift 0); podiel `oppId` z `UO`, ktoré patria detailovým (nie zoznamovým) tabuľkám | G-UO (počiatočné), F5 |
| E3 | z E2: príležitosti s `UO` bez `odd` | v kontrolnej snímke `active=false` alebo chýbajú | sémantika `odd_present` |
| E4 | LIVE detail aktívneho futbalu/tenisu 10 min, potom Cmd+R | `LM` `{version,patch}` súvisle od REST verzie, prázdne verzie, `LMRL`/holé operácie spočítané; REST `since` tvar | G-LM → F4 |
| E5 | multiview s 2 zápasmi | 2 `LMJPID` namespace na jednom sockete | počet kariet |
| E6 | live zápas súčasne v kotve (`MID`/`UO`) a v detaile (`LM`) 10 min | podiel `oppId` zmenených v `LM`, ktoré prišli aj v `UO`, a zhoda hodnôt | G-UOLIVE |
| E7 | hokej (>75): „načítať ďalšie“; samostatne URL `?limit=225` | `incrementalOffer: true` s prírastkom; `?limit=` dá jednu odpoveď so všetkými zápasmi | G-PAGE, list úlohy |
| E8 | kotva na pozadí 30 min (iná karta aktívna), Správca úloh Chrome | pingy/`UO` pokračujú, karta nezahodená, RAM kotvy, RAM detailu | B5, B6, `MAX_TRACKED_TABS` |
| E9 | 10 detailov: Cmd+R s teplou cache vs. klik v SPA | prenesené bajty a počet požiadaviek | strop vykonávateľa |
| E10 | ten istý zápas pred a po začiatku | prienik `oppId` hlavného trhu | história cez fázy |
| E11 | všetky detaily z E2–E10 | `countEventTables` vs. tabuľky, `GROUP_ALL ⊆ eventTables` (≥20 detailov) | `count_shortfall` |
| E12 | výpadok siete počas TOP (DevTools Offline 30 s) | odpoveď `POST v2/matches` a jej tvar | voliteľný parser |
| E13 | jednorazové porovnanie PulseScore `TipsportCZ` (existujúci provider, `PULSESCORE_KEY`, `RateLimiter`) s SK detailmi 20 zápasov v tej istej minúte | podiel zhodných kurzov na spoločných trhoch | D7(b) |

---

## 9. Implementačný plán

Predpoklad: rozpracované zmeny vetvy `docs/tipsport-prematch-discovery` (necommitnuté `hub.py`, `prematch.py`, testy, rozšírenie 0.2.1, dokumenty) sú commitnuté; nová vetva `feat/tipsport-full-coverage`. Každá fáza: zelené `python -m surebet.tests` (existujúce testy bez úprav), izolované demo z README, pri zmene rozšírenia `python -m surebet.tipsport_feed.e2e`. Nové testovacie moduly sa registrujú v `surebet/tests.py` rovnako ako `tests_hub` (assert v `run()`, slovenské texty, `from __future__ import annotations`). Žiadne nové závislosti (sqlite3, zlib, hashlib, queue sú stdlib).

Závislosti: F1 → F2; F3 paralelne s F1/F2; F4 po F1 a D4 (časti podľa G-LM/G-UO); F5 po F4 a G-UO; F6 po F2 (asistovaný) a D1; F7 po F1.

### F1 – Jednotný store, identita, SQLite, API, replay (bez zmeny rozšírenia a WS)

1. `prematch.py`:
   - `_match_meta` pridá `count_event_tables` (`countEventTables`), `in_live` (`inLive`, iba bool).
   - Nová `parse_event_tables(tables: list, at: float) -> tuple[dict[int, dict], int]` vyčlenená z `_parse_detail` (tie isté chyby a vynechania); trh pridá `table_id`, `event_stat_id`, `box_name`; tabuľka/box/bunka uložia nemapované kľúče (okrem `boxes`, `cells`) do `extra`. `_parse_detail` ju použije a do meta doplní `detail_tables`, `event_table_groups: [{group_id, name, table_ids, active}]`, `group_all_ok: bool | None` (`None` bez `GROUP_ALL`).
   - `_parse_offer`: kľúč jednotky rozšíri o `bool(body.get("incrementalOffer") is True)` a `pagination.limit`; nová základná (nie inkrementálna) jednotka toho istého rozsahu odstráni staršie inkrementálne jednotky tohto rozsahu s `received_at` menším.
   - `ingest(endpoint, body, received_at, request_path="", started_at: float | None = None) -> dict | None`: vráti hlbokú kópiu uloženej jednotky `{"key", "endpoint", "request_path", "scope", "page", "started_at", "received_at", "matches", "coverage"}`, pri ignorovanej staršej `None`; `sports` vráti `{"endpoint": "sports", "received_at", "nodes", "edges"}`.
   - `snapshot_json` skladá meta zápasu po jednotkách v poradí `rank` a nepremaže hodnotu inou ako `None` hodnotou `None` (detail nezmaže `count_event_tables` z ponuky). Výstup `/prematch/snapshot` sa mení iba pridanými poľami.
2. Nový `events.py`: `@dataclass(frozen=True)` `RawRestObserved(source: tuple[int, int], endpoint: str, request_path: str, started_at: float, received_at: float, body: object)`, `PrematchUnitObserved(source: tuple[int, int], tab_path: str, unit: dict)`, `LiveChangesObserved(source: tuple[int, int], changes: tuple[OddsChange, ...])`, `SourceOpened(source, mode: str, path: str, at: float)`, `SourceClosed(source, reason: str, at: float)`, `SourceInvalidated(source, reason: str, at: float)`.
3. `receiver.LiveReceiver.__init__(..., on_changes: Callable[[tuple[OddsChange, ...]], None] | None = None)`: v `_on_item` po aplikácii volá `on_changes(r.changes)` pre každý výsledok s neprázdnymi `changes`; nová vlastnosť `revision: int` (+1 pri každom výsledku `snapshot`/`applied`).
4. `hub.FeedReceiver.__init__(..., inbox: Callable[[object], None] | None = None)`: emituje `SourceOpened` pri novej generácii, `SourceClosed` pri `detached`/zániku, `SourceInvalidated` v `_invalidate`, `RawRestObserved` pre každú správu `rest` s `body` (oba režimy), `PrematchUnitObserved` z návratovej hodnoty `PrematchFeed.ingest` (s `started_at` z `_prematch_message`); LIVE zdroje dostanú `on_changes` uzáver emitujúci `LiveChangesObserved`. Nové `live_states(now: float, known: dict[str, int]) -> list[dict]` (`{"channel_id", "source", "path", "revision", "status", "usable", "confirmed_at", "reasons", "matches" | None}`; `snapshot_json()` iba pri zmenenej revízii). `inbox=None` = dnešné správanie.
5. Nový `store.py`: konštanty `FRESHNESS = ("CONFIRMED","TRACKED","SNAPSHOT","AGED","STALE","UNKNOWN")`, `FRESHNESS_SLA_SEC` (4.2), `DETAIL_STATUS = ("NONE","COMPLETE","INCOMPLETE","UNVERIFIABLE")`, `CURRENCY = ("PROVEN_CURRENT","WITHIN_SLA","STALE","NO_ODDS")`, `CHANNEL_KINDS` (4.7), `EVICT_ENDED_AFTER_SEC = 43200`, `RING_SIZE = 50`. Triedy podľa 4.6; `OddsStore(clock, persistence: Persistence | None = None)` s `apply(events: list[object], live_states: list[dict], now: float) -> None` (iba vlákno `store-sync`), `known_live_revisions() -> dict[str, int]`, `restore(rows: dict) -> None`, `view() -> StoreView`. `StoreView` poskytuje `overview()`, `coverage()`, `coverage_matches(set_name, sport, offset, limit)`, `tree(super_sport_id)`, `matches(q, sport, phase, freshness, detail, starts_within_h, offset, limit)`, `match(match_id)`, `channels()`, `scheduler_input()`. Detailový stav, aktuálnosť a triedy presne podľa 4.1–4.2; `RawRestObserved` sa iba posunie do perzistencie; LIVE zoznam: väzby `live_list` z `live_states`, história z `LiveChangesObserved`; PRE-MATCH: väzby `prematch_rest` z jednotiek (snímka nezastará zatvorením karty); konflikt identity podľa 4.7; zápisy histórie z rozdielov väzieb toho istého druhu kanála.
6. Nový `persist.py`: `Persistence(path: str, history_days: float, raw_hours: float)` so schémou 4.7, `submit(batch)`, `load_last_known() -> dict`, `read_history(match_id: int | None, opp_id: int | None, limit: int) -> list[dict]`, `state -> str` (`OK`/`DEGRADED`/`ERROR`/`DISABLED`), retencia každých 10 min, `coverage_samples` každých 60 s, stav zmenených zápasov každých 30 s, história a surové telá po 1 s alebo 2 000 riadkoch.
7. Nový `api.py` + `receiver.make_server(receiver, host, port, extension_ids, store: OddsStore | None = None, persistence: Persistence | None = None)`: `GET /api/v1/overview`, `/api/v1/coverage`, `/api/v1/coverage/matches?set=none|complete|incomplete|unverifiable|proven_current|within_sla|stale|no_odds&sport=&offset=&limit=`, `/api/v1/tree?sport=`, `/api/v1/matches?…`, `/api/v1/matches/<id>`, `/api/v1/history?match_id=&opp_id=&limit=`, `/api/v1/sources`; pri `store is None` 503. Rovnaká kontrola `Host` ako dnes. Existujúce trasy bez zmeny; všetky volania `make_server(` aktualizovať (nájsť cez LSP references).
   Tvar `/api/v1/overview`: `{"generated_at", "collection": {"state","reason","since"}, "persistence": {"state","queue","dropped_batches"}, "gates": {"uo","lm"}, "counts": {"sports_discovered","sports_with_odds","competitions_discovered","competitions_with_odds","matches_announced","matches_identified","matches_live","matches_prematch","markets","selections","selections_by_freshness": {...}}, "coverage": {...}, "throughput": {"1m": {"ws_messages_per_s","odds_changes_per_s","rest_bodies_per_min"}, "15m": {...}}, "channels": [{"channel_id","kind","state","tab_id","path","matches","selections","fresh_as_of","age_s","reasons"}], "last_success": {"live_list","live_detail","prematch_rest","prematch_room"}}`; `matches_live` počíta iba `notStarted: false`.
   Tvar `/api/v1/coverage`: `{"generated_at", "discovery": {"announced", "identified", "ratio", "catalog_captured_at", "by_node": [{"node_type","node_id","title","count","identified"}]}, "main_odds": {"count","ratio"}, "detail": {"NONE","COMPLETE","INCOMPLETE","UNVERIFIABLE","reasons": {"group_all_missing_tables","count_shortfall","orphan_updates","offer_type_changed","parse_rejected"}, "tables_known","tables_expected","matches_with_expected"}, "currency": {"PROVEN_CURRENT","WITHIN_SLA","STALE","NO_ODDS"}, "by_sport": [{"super_sport_id","name","identified","detail": {...},"currency": {...}}], "by_start_bucket": [{"bucket": "live"|"le1h"|"le6h"|"le24h"|"le72h"|"gt72h", ...}]}`; `ratio` je `null` bez katalógu alebo ak čitateľ prekročí menovateľa.
   Tvar `/api/v1/matches/<id>`: `{"match": {meta, "phase", "start_at", "detail_status", "detail_reasons", "currency", "tables": int | null, "count_event_tables", "event_table_groups"}, "markets": [{"event_id","table_id","table_name","box_name","event_stat_id","event_group_id","label","mapping_status","selections": [{"opp_id","label","name","effective": {"odd","enabled","odd_present","freshness","channel_kind","observed_at","changed_at","fresh_as_of","conflict"}, "bindings": [...]}]}], "detail_snapshots": [...], "identity_conflicts": [...]}`; 404 pre neznáme ID; `mapping_status` je `null` do F7.
8. `receiver.main`: `inbox = queue.SimpleQueue()`, `FeedReceiver(..., inbox=inbox.put)`, `Persistence` + `load_last_known()` + `store.restore()` pred štartom HTTP, vlákno `store-sync` (1,0 s; výnimka sa zaloguje a slučka pokračuje). CLI: `--db` (predvolene `tipsport_feed.sqlite3` v CWD), `--no-db`, `--history-days` (7), `--raw-hours` (48), `--replay SÚBOR`, `--replay-speed` (0 = bez čakania; inak spí rozdiel pôvodných `at` delený rýchlosťou). Replay číta záznam `--record` (`{received_at, client, source, message}`) aj holé správy protokolu 1 (zdroj `{tab_id: 1, generation: 1, path: "/live", mode: "live"}`), zachová poradie, `client` aj `source`, prepíše `at`/`started_at` na čas vloženia a volá `receiver.accept` po dávkach jednej karty. `.gitignore`: `tipsport_feed.sqlite3*`.
9. Testy `tests_store.py`: `_test_ping_of_other_channel_does_not_refresh`, `_test_effective_value_precedence` (CONFIRMED nad novším SNAPSHOT; konflikt dvoch CONFIRMED), `_test_prematch_binding_stale_after_start`, `_test_snapshot_ages_not_stales_on_tab_close`, `_test_live_disconnect_marks_stale_keeps_last_known`, `_test_units_survive_fast_generation_change` (dve generácie v jednom ticku, obe jednotky v store), `_test_detail_status_rules` (GROUP_ALL chýbajúca tabuľka → INCOMPLETE; bez GROUP_ALL → UNVERIFIABLE; `countEventTables` > tabuľky → INCOMPLETE `count_shortfall`; rovnosť sama COMPLETE nespôsobí bez GROUP_ALL), `_test_identity_conflict_isolated`, `_test_history_from_binding_diff`, `_test_coverage_never_claims_unknown` (bez katalógu `announced` a pomer `None`; čitateľ > menovateľ → `None`), `_test_view_is_immutable_during_apply` (čítajúce vlákno počas `apply` vidí konzistentný starý alebo nový pohľad). `tests_persist.py`: `_test_restart_restores_only_stale`, `_test_history_retention`, `_test_write_failure_degrades_without_crash`, `_test_concurrent_history_read_during_write`, `_test_raw_dedup`. `tests_prematch.py`: `_test_count_event_tables_and_groups`, `_test_parse_event_tables_matches_previous_detail_output`, `_test_extra_fields_preserved`, `_test_incremental_offer_extends_base_unit`, `_test_new_base_drops_older_increments`, `_test_ingest_returns_unit`.

### F2 – Dashboard a kapacitný plán (čítanie)

1. `scheduler.py` (čistý): `SchedulerConfig`, `SchedulerState`, `Target(kind: str, match_id: int | None, node: tuple[str, int] | None, url: str | None, deadline: float, ttl: float, factors: dict, reason: str)`, `SchedulerPlan` (polia z 5), `plan(view, state, config, now) -> SchedulerPlan` presne podľa 5. Bez vykonávateľa `capacity_per_hour` = pozorované detaily/h (môže byť 0 → `eta_first_pass_h = None`).
2. `GET /api/v1/plan` (`SchedulerPlan` ako JSON).
3. `dashboard/index.html`, `app.js`, `app.css` podľa 6; trasy `GET /dashboard`, `/dashboard/app.js`, `/dashboard/app.css` (presný zoznam súborov, CSP hlavička); `/` pridá odkaz.
4. Testy `tests_scheduler.py`: `_test_every_match_gets_deadline` (1 florbalový zápas medzi 1 000 futbalovými má konečný termín a pri `C ≥ D` je obslúžený do `TTL`), `_test_stretch_applies_uniformly`, `_test_never_detailed_first_in_edf`, `_test_missing_url_is_unreachable_not_dropped`, `_test_eta_none_when_capacity_below_refresh`, `_test_factors_bounded`.

### F3 – Analytický nástroj a experimenty (paralelne)

1. `har_audit.py`, CLI `python -m surebet.tipsport_feed.har_audit CESTA [--match ID] [--json] [--scan-js]`, vstup HAR alebo `--record` JSONL. Výstup: REST podľa `(metóda, cesta s {id})` (počet, statusy, veľkosti, intervaly, `incrementalOffer`, `pagination`); WS podľa `(smer, namespace normalizovaný na MID{id}sk/LMJPID{id}sk/S{session}, udalosť)`; tvar payloadov (kľúče/typy, hĺbka 4) pre `LE`, `LMEG`, `LM`, `UO`; miestnosti: `40` → `JOIN_ROOM` → prvý `UO` na namespace, `44`; `UO` po zápasoch (rámce, `oppId`, bez `odd`); `--match`: `UO` vs. detailové bunky, drift podľa 4.5 medzi prvou a poslednou snímkou, súvislosť `LM` verzií; `--scan-js`: šablóny `/rest/offer/` a enumy `PrefixNamespaceEnum`, `MatchMsgTypeEnum`, `LiveMsgTypeEnum`, `SocketEvent` zo skriptov HAR. Redakcia: nikdy hlavičky, cookies, hodnoty query (iba názvy), kľúče `sid`/`token*`/`auth*`/`session*`, namespace `S<uuid>` → `S{session}`, z handshake iba `pingInterval`/`pingTimeout`.
2. `tests_audit.py`: `_test_redacts_session_identifiers`, `_test_normalizes_room_namespaces`, `_test_room_lifecycle_counts` (`40` bez `JOIN_ROOM` sa nepočíta ako miestnosť), `_test_uo_drift_against_later_detail`, `_test_scan_js_extracts_enums` (syntetický text skriptu).
3. Používateľ vykoná E1–E13; výsledky zapísať do observations a known-issues; stavy brán G-ANCHOR, G-UO (počiatočný), G-LM, G-UOLIVE, G-PAGE.

### F4 – Pasívne zachytávanie delta kanálov (rozšírenie 0.3.0; po D4)

1. `background.js`: sockety sa sledujú v oboch režimoch; preposielané navyše iba: prijaté `40/`, `41/`, `44/` pre `MID\d+sk` a `LMJPID\d+sk` (`ws_ns`/`ws_ns_closed` s `namespace`); odoslané `42/MID\d+sk,["JOIN_ROOM"|"LEAVE_ROOM",{"room":X}]` → `ws_room_join`/`ws_room_leave {socket, namespace, room}` iba ak `X` zodpovedá `/^[A-Z_]{1,32}$/`; odoslané `41/` týchto namespace → `ws_ns_closed direction:"sent"`; prijaté `42/MID\d+sk,["UO"|"MOTCH",…]` a `42/LMJPID\d+sk,["LM"|"LMRD"|"LMRL",…]` → `ws_event`; binárne rámce týchto namespace → `frame_error`. Všetko ostatné (`S…`, `B`, `F_*`, `LMSID`, `LEF`/`LMEGF`, tikety, iné odchádzajúce dáta) sa naďalej zahodí. REST: LIVE `/rest/offer/v3/live/matches/\d+/patches` → `live_detail` (akékoľvek ID na LIVE karte); PRE-MATCH `/rest/offer/v2/matches` → `matches` iba ak E12 dodá vzorku (inak bez zmeny). Sledovaným kartám `chrome.tabs.update(tabId, {autoDiscardable: false})`. `config.js` `maxTrackedTabs: 10`, `Network.enable` buffre `maxTotalBufferSize: 20_000_000`, `maxResourceBufferSize: 5_000_000`; pripojenie nad limit sa odmietne a popup to zobrazí.
2. Hub smerovanie podľa `namespace`: `^(LE|LMEG)` → `LiveReceiver` (bez zmeny); `^LMJPID\d+sk$` → `LiveDetailEngine`; `^MID\d+sk$` → `RoomTracker`; transportné udalosti (`ws_open/closed/error/ping/handshake`, `transport_gap`, `detached`) → všetkým trom. PRE-MATCH zdroje dostanú `RoomTracker` a spracúvajú WS správy bez invalidácie ponuky; `need_snapshot` PRE-MATCH ostáva `False`.
3. `rooms.py` podľa 4.3 a `live_detail.py` podľa 4.4; inbox udalosti `RoomEvent(source, socket_id, match_id, kind, at, updates: tuple)` a `LiveDetailObserved(source, match_id, state, version, tables | None, at)`. Store: druh kanála `prematch_room` a `live_detail`, triedy podľa 4.2 (TRACKED pre LIVE iba po G-UOLIVE).
4. Ak G-LM neprejde: `live_detail` iba REST snímka (SNAPSHOT); udalosti `LM` sa počítajú, neaplikujú.
5. `devmock.py`: server odpovie `40/MID{id}sk,{"sid":"mock"}`, prijme `JOIN_ROOM`, posiela `UO` (aj bez `odd`), riadiace endpointy na odpojenie namespace, výpadok socketu a `LM` patche s verziami/medzerou/`LMRL` na live detaile. `e2e.py` scenáre: „UO po JOIN je TRACKED, výpadok → SNAPSHOT“, „40 bez JOIN nie je členstvo“, „LM súvislé → CONNECTED, medzera → STALE“, „odchod z live detailu nezmení stav LIVE zoznamu“, „limit kariet“, „súkromné rámce sa neposielajú“.
6. Testy `tests_rooms.py`: `_test_ns_connect_without_join_is_not_membership`, `_test_join_then_uo_sets_member_since`, `_test_snapshot_before_membership_is_not_tracked`, `_test_socket_close_ends_membership`, `_test_uo_without_odd_kept_raw`, `_test_orphan_uo_marks_incomplete`, `_test_foreign_match_opp_is_conflict`, `_test_tracked_never_after_start`. `tests_live_detail.py`: `_test_rest_value_then_contiguous_lm`, `_test_empty_version_mismatch_stales`, `_test_bare_op_stales`, `_test_lmrl_and_lmrd`, `_test_mid_and_lmjpid_frames_do_not_unconfirm_live_list`.
7. `AGENTS.md` a `docs/tipsport-live-feed.md`: povolené udalosti rozšíriť o `UO`, `MOTCH`, názov miestnosti z `JOIN_ROOM`/`LEAVE_ROOM` a `LM`/`LMRD`/`LMRL` (bez `sid`, tokenov, tiketov).

### F5 – Kontroly, drift a PRE-MATCH scanner (po G-UO a D2)

1. Store: kontroly a drift podľa 4.5, tabuľka `drift_checks`, `meta.uo_gate`, `POST /api/v1/gates/uo/reset` (Host + `Origin: http://127.0.0.1:<port>` + `X-Surebet: 1`).
2. Iba ak `uo_gate = PASSED` a D2 = áno: `GET /scanner/prematch` (TRACKED, nezačaté zápasy so `start_at > now + 120`, VERIFIED trhy; tvar ako `/snapshot` + `fresh_as_of` na príležitosti), provider `providers/tipsport_sk_prematch.py` `TipsportSKPrematch` (`Quote.updated = fresh_as_of`), `TIPSPORT_SK_PREMATCH=0`, `TIPSPORT_SK_PREMATCH_URL` (predvolene `TIPSPORT_SK_LIVE_URL`), registrácia v `main.build_providers()` a `web.py` `SETTINGS`.
3. Testy: `_test_drift_missed_change_fails_gate`, `_test_gate_requires_thresholds`, `_test_failed_gate_demotes_tracked`, `_test_prematch_provider_only_tracked_verified`.

### F6 – Vykonávateľ a ochrana (asistovaný; autonómny iba pri D1 = autonómny)

1. `CollectionGuard` v hub podľa 5; `/ingest` odpoveď pridá `"paused": bool`; `POST /api/v1/collection/pause|resume` (rovnaká kontrola ako F5.1: `Host`, `Origin: http://127.0.0.1:<port>`, `X-Surebet: 1`).
2. `POST /api/v1/scheduler/claim {"slot": "detail"|"list", "tab_id": int}` (kontrola `Origin` ako `/ingest`) → `{"target": {...} | null, "retry_after_s", "paused"}`; úspech = detail zápasu (alebo ponuka uzla) z ľubovoľnej karty do `TARGET_TIMEOUT_SEC = 30`, inak backoff `300·2^k` s, `k ≤ 6`.
3. Rozšírenie: popup „Nastaviť ako slot vykonávateľa“ (`slotTabIds` v `chrome.storage.session`, detail v slote sa vyberá automaticky), tlačidlo „Ďalší cieľ“ a `commands` `next-target` (`Alt+Shift+N`) → claim → overenie URL `^/(kurzy|live)/` → `chrome.tabs.update(slot, {url: CONFIG.origin + path})`. Pri pauze bez claimu a bez auto-resyncu.
4. Iba pri D1 = autonómny: prepínač „Rotátor“ na slote (predvolene vypnutý), pevný interval `ROTATOR_INTERVAL_SEC = 15`, `ROTATOR_MAX_PER_HOUR = 240` na kartu, max. 2 sloty, žiadna náhodnosť, zastavenie pri pauze, zatvorení karty alebo navigácii, ktorú nespustil rotátor; banner v dashboarde; úprava `AGENTS.md`. Ak E9 dá priemer plného načítania >1 MB, `ROTATOR_MAX_PER_HOUR = floor(200 MB / priemer)`.
5. Testy `tests_scheduler.py` doplniť: `_test_claim_respects_interval_and_hourly_cap`, `_test_pause_blocks_claims`, `_test_denial_status_pauses`, `_test_backoff_after_timeout`. E2E: slot + claim → navigácia na detail v `devmock` → zachytený detail → úspech; karta nad limit sa nepripojí.

### F7 – Klasifikácia trhov (scanner bez zmeny správania)

`market_map.py`: `@dataclass(frozen=True) MarketRule(super_sport_ids: frozenset[int], event_group_id: str | None, event_stat_id: str | None, status: Literal["VERIFIED","CANDIDATE"], evidence: str)`, `classify(super_sport_id: int, event_group_id: str | None, event_stat_id: str | None, label: str | None, selections: list[dict]) -> Mapping | None`, `Mapping(scanner_key: str, outcomes: dict[int, str], status: str)`. Počiatočné VERIFIED pravidlá = presne dnešný `_winner_key` (`h2h`, `h2h_regtime`, trhy s `label` vynechané). `TipsportSKLive` používa `classify`; `_test_provider_mapping` bez zmeny. Dashboard zobrazí status (`VERIFIED`/`CANDIDATE`/`UNMAPPED`); plánovač použije faktor 0,75 pre zápasy s VERIFIED trhom. Nové pravidlá iba s dôkazom pravidiel vyhodnotenia v observations a vlastným testom.

---

## Kritické súbory

- `surebet/tipsport_feed/hub.py` – `accept`, `_prematch_message`, `_invalidate`: emisia inboxu, smerovanie namespace (F4), `CollectionGuard`.
- `surebet/tipsport_feed/prematch.py` – `_parse_offer` kľúč (`:363`), `_parse_detail` → `parse_event_tables`, `ingest` návratová hodnota, meta zlučovanie v `snapshot_json`.
- `surebet/tipsport_feed/receiver.py` – `LiveReceiver._on_item` (`:224-251`, `on_changes`, `revision`), `make_server` (`:708-782`), `main` (`:785-814`).
- `surebet/tipsport_feed/chrome_extension/background.js` – `FORWARD_EVENTS`/`LIVE_NAMESPACE` (`:32-33`), `onSocket`/`onFrame`/`onFrameSent` (`:502-560`), `ensureAttached` (limit kariet).
- Klientsky JS v `assets/tipsport-premach` (`/web/129/_next/static/chunks/0eoyupv866y36.js`, `2e2ut7h7u5gzz.js`, `370u0kdy3ug3z.js`, `1nw9z5vemujz9.js`, `1kp8t979gl8j9.js`) – referencia protokolu; nikdy necitovať do repozitára celé, iba zistenia.

## Overenie

- Každá fáza (koreň repozitára): `source venv/bin/activate && python -m surebet.tests`; Python 3.11: `uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.tests`. Izolované demo podľa README (dočasný CWD, `PYTHONPATH` na koreň, prázdne `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_LIVE_TOKEN`, `TELEGRAM_LIVE_CHAT_ID`), kontrola vzniknutého `state.json`.
- F1 smoke (port 8799, aby nekolidoval s bežiacim receiverom):
  1. `python -m surebet.tipsport_feed.receiver --port 8799 --db /tmp/tsfc.sqlite3 --replay "/tmp/tipsport-021-Fri Nov  6 09:44:03 CET 2026.jsonl" --replay-speed 0`; `curl -s http://127.0.0.1:8799/api/v1/coverage` → `discovery.identified = 206` (unikátne ID v telách `offer`/`top` tohto záznamu), `discovery.announced = 2114`, `detail.NONE = 206`; `curl -s http://127.0.0.1:8799/prematch/snapshot` má rovnaký tvar ako pred zmenou.
  2. Tým istým príkazom s `/tmp/tipsport-detail.jsonl` → `/api/v1/matches/8736344` má `detail_status = "COMPLETE"`, 16 tabuliek, 116 príležitostí; `/api/v1/history?match_id=8736344` vráti 116 riadkov `added` a 0 `changed`.
  3. `--replay surebet/tipsport_feed/fixtures/live_capture_2026-11-05.jsonl --no-db` → počas replayu je v `/api/v1/overview` kanál `live_list` `CONNECTED` a jeho `matches` = počet zápasov v `/snapshot`; do 60 s po konci sú väzby `STALE`; `/snapshot`, `/odds`, `/status` odpovedajú ako predtým.
  4. Reštart s `--db /tmp/tsfc.sqlite3` bez replayu → `/api/v1/matches/8736344` vracia väzby iba `STALE`, história ostáva.
  Ak záznamy v `/tmp` chýbajú, kroky 1–2 sa vynechajú a overenie stojí na testoch F1.
- F2: receiver z bodu 1–2 + prehliadač na `http://127.0.0.1:8799/dashboard`: všetkých 7 pohľadov sa vykreslí; `#/pokrytie` ukáže 206 identifikovaných, 205 bez detailu, 1 úplný detail a kapacitný panel s `eta_first_pass_h = null` (bez vykonávateľa); `/odds` a `/prematch` vracajú pôvodné stránky.
- F3: `python -m surebet.tipsport_feed.har_audit assets/tezt` uvedie `LEIsk/LE 33`, `LMEGIsk/LMEG 32`, `LMJPID{id}sk` bez udalostí; `--scan-js assets/tipsport-premach` nájde `UO`, `JOIN_ROOM`, `LM`, `MID`, `LMJPID`.
- F4–F6: `python -m surebet.tipsport_feed.e2e` so scenármi z F4.5 a F6.5; replay záznamov E1/E2/E4 cez `--replay` ukáže TRACKED/CONFIRMED podľa brán.

## Rozhodnutia pred implementáciou

| ID | Rozhodnutie | Možnosti | Odporúčanie |
|---|---|---|---|
| D1 | Vykonávateľ | žiadny / asistovaný / autonómny (≤2 karty, ≤240 navigácií/h/karta) | **asistovaný**; autonómny až po D7(a). Bez autonómneho režimu alebo licencovaného feedu úplné pokrytie dosiahnuté nebude (B2, B7) |
| D2 | PRE-MATCH do scannera | nie / áno po G-UO, iba TRACKED + VERIFIED | **áno po G-UO** |
| D3 | Zberový profil | bežný prihlásený / samostatný | **samostatný profil**, neprihlásený ak E1 potvrdí rovnaké kurzy; oprávnenie tým nevzniká |
| D4 | Preposielať `UO`, `MOTCH`, názov miestnosti, `LM`/`LMRD`/`LMRL` a zmeniť `AGENTS.md` | nie / áno | **áno** (bez nich žiadna delta aktuálnosť detailov) |
| D5 | Retencia | história 48 h / 7 dní / 30 dní; surové REST 24 / 48 h | **história 7 dní, surové 48 h** |
| D6 | SLA aktuálnosti | tabuľka 4.2 / vlastná | **tabuľka 4.2** |
| D7 | Oprávnenie a licencia | (a) písomná žiadosť Tipsportu / partner program; (b) PulseScore ako zdroj úplnosti (CZ, E13); (c) pokračovať M0–M2 osobne bez redistribúcie | **(a) a (b) paralelne**, M3 až po (a) |
| D8 | `MAX_TRACKED_TABS` | 6 / 10 / 14 | **10** |

## Predpoklady a záložné postupy

- Kým rozpracované zmeny vetvy nie sú commitnuté, implementácia nezačne.
- E1 zlyhá (kotva neukáže všetky zápasy alebo neviaže miestnosti): kotvami sa stanú stránky športov/súťaží podľa pravidla list úloh (≤75 zápasov), počet kariet podľa D8; zvyšok ostane REST (B2 platí).
- E2 zlyhá (`missed_change > 0`): `TRACKED` sa nepoužije (`uo_gate = FAILED`), všetko PRE-MATCH je `SNAPSHOT`, D2 automaticky nie, dashboard ukáže deficit kapacity; odporučiť D7(b).
- E3 vyvráti sémantiku klienta: `UO` bez `odd` → `enabled = None`, väzba `UNKNOWN`, naplánovať re-detail.
- E4 zlyhá: LIVE detail iba REST `SNAPSHOT` (F4.4).
- E6 zlyhá: LIVE detail mimo multiview ostáva `SNAPSHOT`/rotácia (B4 trvá).
- E7: `?limit=` nefunguje → súťaže >75 s `needs_load_more` iba asistovane; nedôjde-li k `incrementalOffer`, logika F1.1 ostáva neškodná.
- E9: plné načítanie >1 MB → strop rotátora podľa F6.4.
- Neprihlásený profil nedostáva kurzy: samostatný prihlásený profil bez tiketovej karty; právny stav sa nemení.
- RSS receivera >500 MB pri plnom katalógu: `RING_SIZE = 0` (história iba v SQLite) a `--raw-hours 24`.
