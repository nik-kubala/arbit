# Redesign aplikácie – odovzdanie pre ARCH

## Inspector – kandidát na schválenie, 12. 12. 2026

Vetva `feat/inspector-full-parity-20261211` vychádza z `4d37062` (nasadený kód `1e195e9` a záznam o nasadení). **Tento kandidát nie je nasadený.** Klasická stránka `/` ostáva dostupná. Nasledujúca matica platí pre operátorskú stránku `/operator/redesign/`, nie pre samostatný náhľad.

| Oblasť pôvodného Inspectora | Stav v RC | Dôkaz z izolovaného overenia |
|---|---|---|
| Aktuálne, filtre, prepočet vkladov, overenie | Implementované | Lane A z `/api/arb`; overená trojcestná kombinácia s prepočtom, predbežná karta bez garancie oddelene. Neúspešná revalidácia nepridelila overenie. |
| Kandidáti Scannera | Implementované | Výhradne `GET /api/arb/pending`. Dve neoverené karty, upozornenia na identitu a pravidlá, žiadne tlačidlá, vklady ani odkazy. V LIVE zmizli aj z počtov športov. |
| Archív, detail, epizódy | Implementované | Predvolené `state=ended` vylučuje skupiny s aktívnou epizódou. Stránky po 20, kurzor viazaný na filtre. `šAĽA 129` našlo jedinú skupinu zo 130 aj mimo načítaných strán. Text sa hľadá aj v starších epizódach, ďalšie filtre hodnotia reprezentanta skupiny. |
| Stávkovky a odkazy | Implementované | Natívny názov, trh, výber a ID. Zachytené ciele Fortuna/Niké bez otvorenia webov. V diagnostike možno zobraziť validovanú zdrojovú URL aj bez možnosti predvyplniť tiket; cudzia doména, token a neplatná URL neprešli. |
| Katalóg, vyhľadávanie, diagnostika a kanál zmien | Implementované | Replay Fortuna/Niké, natívny strom aj zjednotené kurzy, vyradenia, potvrdenia, SSE, stránkovanie zmien a raw detail na vyžiadanie. `ufo:opt:1xn-014-002-02` → domáci 3,50. |
| Proxy a výpadky | Implementované | Uloženie a test na loopback, návrat do DIRECT; API nevrátilo heslo. Hlásenia a potvrdenie výpadku používa pôvodný modul `/proxy.js`. |
| Identita, opravy a Review Queue | Implementované | Hlásenie nesprávnej zhody → `rejected` a návrh `identity` s dôkazmi. Pôvodný modul Review: export XLSX, náhľad bez zápisu, potvrdenie rovnakých bajtov s hashom. Testovací riadok `defer` → revízia 2, dôkazy ostali. |
| Hľadanie a porovnanie A/B | Implementované | Profily, štart/stop, porovnanie, vysvetlenie rozdielu a kontrola pred povýšením. Šesť spoločných vstupov, jedna spoločná príležitosť; rozdiel prahu istoty 0/90. Bez povýšenia produkčného profilu. |
| Prevádzka, guard, ovládanie a obnova | Implementované | `GET/POST /api/collection` cez UNIX socket a `Actions` s testovacím hostiteľom. Individuálny štart, hromadný štart/stop, review a samostatná obnova 4 → 5. Zmena incidentu pri otvorenom potvrdení zrušila akciu bez POST. Nová generácia bez potvrdeného trhu nie je zdravý zber. |
| Kvalita a prenosy | Implementované | Zoradenie zdrojov, detail, percentily výberov, pokrytie, požiadavky, zmeny a výkon. Prenos `rx + ws_rx` oddelený od tela odpovede (2,60 vs. 8,00 MB v teste). Medzery v meraní nie sú nuly. |
| BetTracker | Mimo zadania | Operátorský režim ho nepripája; nemení úložisko ani účtovanie. |

### Rozhodnutia a hranice overenia

- **Oracle:** nepridávať zápisy do sprostredkovateľa náhľadu. Celý operátorský dizajn poskytuje samotný Inspector s existujúcimi kontrolami Host/Origin a CSP. Meta značka riadi zobrazenie, nie oprávnenia. `GET /api/arb` môže revalidovať a zapisovať históriu; nepatrí do read-only proxy.
- **Review:** opravené opakovanie hlásenia po strate odpovede (pôvodný pokus a epizóda 11, nie nástupca 22), platnosť identity pri posune hodín o hodinu a overené natívne odkazy v diagnostike Tipsport/SYNOTtip. Druhá nezávislá kontrola hranice API sa nespustila pre nedostupné konto poskytovateľa. Integrátor skontroloval obmedzenia trás a testy 403/404, neplatné cesty aj väzbu kurzora na filtre.
- **Testy:** `python -m surebet.tests` z oddeleného pracovného adresára na Pythone 3.11 a 3.14; po integrácii cielené testy Inspectora, obnovy a CAS na oboch verziách. `node --test surebet/inspector/redesign/static/*.test.mjs surebet/inspector/test_arbview*.mjs` – 15/15. Chromium 1440 a 390 px cez lokálny Inspector. Pri jednom rýchlom opätovnom načítaní sa prerušilo spojenie pri sťahovaní modulov; ďalšie načítanie a kontroly prešli.
- Replay používal aktualizované časy potvrdenia. Overená kombinácia, incident, archív, register, systémová telemetria a údaje XLSX boli lokálne testovacie dáta. Test nedokazuje živú čerstvosť, oprávnenia produkčného systemd ani dostupnosť webov stávkoviek.

### Aktivácia a návrat až po schválení

1. Pred zmenou zaznamenať efektívny `ExecStart`, cesty k vydaniu, drop-iny, stav hľadania, vklad a konfiguráciu socketu. Overiť guard, rezervu pamäte a zálohu. Použiť iba schválený commit RC pre Inspector, nie celý server. Žiadna migrácia DB.
2. Zachovať všetky pôvodné argumenty a `SUREBET_COLLECTION_SOCKET` alebo `--collection-socket`. Pridať `--operator-origin http://127.0.0.1:18790`, ak operátor používa SSH tunel `-L 18790:127.0.0.1:8790`. Musí sedieť presný pôvod v prehliadači. Bez konfigurácie je nová cesta 404.
3. Reštartovať iba Inspector. Overiť pin procesu, klasickú stránku, `/operator/redesign/`, archív, pending a stav brokera. Ak predtým bežalo hľadanie, obnoviť ho s pôvodným vkladom. Neobnovovať zdroje ani guard.
4. **Návrat:** na okamžitý návrat použiť `/`. Pri regresii servera obnoviť uložený pin Inspectora a jeho pôvodné argumenty a drop-iny, načítať konfiguráciu systemd a reštartovať iba Inspector. Zopakovať kontrolu hľadania a dát. Nevracať databázy, rozhodnutia Review, generácie ani naučený stav na staršiu verziu.

## Pôvodný návrh samostatného náhľadu (historický záznam)

Nová, samostatná dizajnová vetva `design/app-redesign-20261209` (worktree `/private/tmp/surebet-app-redesign-20261209`). Nahrádza zamietnutý terminálový dizajn. Nič z toho nie je nasadené ani zlúčené; schváliť ho musí vlastník projektu.

## Štruktúra aplikácie

| Oblasť | Hash cesta | Obsah |
|---|---|---|
| Arbitráž | `#/arbitraz` | filtre (6 stávkoviek, športy, ROI od/do, začiatok zápasu, zoradenie) · zoznam · detail vpravo (na mobile samostatná obrazovka) |
| BetTracker | `#/bettracker` | súhrnné karty, vývoj zisku, podiel stávkoviek, šport/typ, týždeň, mesiace, kalendár, zostatky, história s filtrami |
| Administrácia | `#/admin/{prehlad,prevadzka,stavkovky,kvalita,diagnostika}` | samostatný režim (tlačidlo „Administrácia“ v záhlaví, „Späť do aplikácie“) |

Kód: `surebet/inspector/redesign/` (vanilla ES moduly, žiadny build, žiadne CDN). Admin číta tie isté cesty ako skutočný Inspector (`/api/books|ops|host|servers|quality/history|bandwidth`), takže pôvodné trasy a API ostávajú.

## Skutočné vs. ukážkové dáta

| Časť | Zdroj v preview | Poznámka |
|---|---|---|
| Výpočty vkladov, výplat, ROI | **skutočný** `surebet.arbitrage.allocation_presentation` (mock riadky ním prechádzajú) a JS optimalizátor krížovo overený proti nemu (`tests_redesign.py`) | |
| Príležitosti (`/api/app/arb`) | **mock** `arb_mock.py` (28 riadkov, 2 aj 3 nohy, rôzne varovania) | tvar riadku = `Lane.view()` z `inspector/arb.py` + polia z tabuľky nižšie |
| BetTracker + zostatky | `bettracker_store.py` poskytuje transakčný SQLite ledger; demo záznamy majú `source: "preview-demo"` | HTTP zapojenie a výber adresára vlastní integračná vetva. BetTracker nikdy nekontaktuje stávkovku. |
| „Toto nie je arbitráž“ | lokálny `review.json` v `--data-dir` | skutočný Inspector má `POST /api/arb/incorrect-match` – pozri nižšie |
| Administrácia | predvolene **mock** `admin_mock.py`; s `--upstream http://127.0.0.1:18790` **len GET** z read-only produkcie (cache 10 s) | overené proti tunelu 127.0.0.1:18790 |
| Odkazy na stávkovky | `/preview/bookmaker-page?...` (lokálna ukážková stránka) | v produkcii sa ukáže iba `deep_link.event_url`, inak je tlačidlo vypnuté (nič sa nevymýšľa); neoverené príležitosti odkaz nedostanú |
| Logá stávkoviek | **v repozitári neexistujú žiadne skutočné logá**; štítky sú text vo farbách značky (`core.js` `BOOKS`) | skutočné SVG/PNG stačí vložiť ako `static/logos/<kľúč>.svg` (meta ich zoznam ponúka, `setLogos` ich použije) |

Preview sa nikdy nepripája na produkčný zápis, bookmakerov ani PulseScore. `/api/arb` produkcie sa neproxuje (nie je read-only).

## Čo musí dodať backend (chýbajúce zmluvy)

Každý riadok `Lane.view()` má dnes nohy s `outcome, bookmaker, family, price, stake, link, event_link, deep_link{…}, market_name, selection_name, event_name, quote_age_sec …`. UI potrebuje (v mocku sú pod týmito menami):

| Pole | Význam | Poznámka |
|---|---|---|
| `leg.native_event{home,away,competition,start_at}` | presné názvy tímov/súťaže/čas **presne ako ich dodala stávkovka** | detail nikdy nenahrádza normalizovanými názvami |
| `leg.name_similarity{home,away}` | podobnosť názvov (0–100) | spúšťa varovanie „Názvy tímov sa líšia viac ako zvyčajne“. Matcher má iba párové `match_confidence.pairs[].score`, preto stačí premietnuť ho (do oboch polí); nové per-tím čísla nevymýšľať |
| `leg.fixture` | natívne ID zápasu | do „Detaily“; „overené/neoverené“ sa berie z `row.identity_verified` (overenie je vlastnosť párovania, nie nohy) |
| `row.payout_basis` | báza výplaty (`market_outcomes` …) z `allocation_presentation` | UI optimalizuje **iba** pri explicitnom `market_outcomes`; chýbajúca báza = fail-closed (iba sumy z enginu) |
| `row.checks` | počet kontrol/revalidácií | do „Detaily“ |
| `row.alternatives[]` | rovnaký trh/výber u iných stávkoviek: `{bookmaker, market_name, selection_name, price, confirmed_age_sec, compatible: bool, reason}` | **jediný skutočne nový a drahý kontrakt** (dopyt do store podľa kanonického trhu/výberu). `compatible` iba z kanonického mapovania (`markets.py`/`ingestion/semantics.py`), vek z `quote_updated_at`; v mocku je náhodná – nie dôkaz |
| `POST /api/arb/evaluate` (voliteľné) | prepočet vkladov na serveri | UI používa lokálny optimalizátor; engine zostáva jediný zdroj pravdy pre garanciu – pri integrácii rozhodnúť, či ho volať |
| BetTracker perzistencia | `/api/app/bets`, `/api/app/balances` | HTTP integrácia používa lokálny SQLite ledger a vždy číta čerstvú serverovú autoritu pri prvom pridaní. |
| Výsledky zápasov | žiadny spoľahlivý zdroj v repozitári | vyhodnotenie je **vždy ručné** s potvrdením, nič sa nehádže automaticky |
| „Toto nie je arbitráž“ | použiť existujúci `POST /api/arb/incorrect-match {key, reason, author, report_id, attempt_id, episode_since}` | preview posiela rovnaký tvar aj s dôkazom (snapshot riadku); príležitosť sa ukončí, pravidlá sa nemenia, nič sa nemaže |

Ochrany: predbežná zhoda, nezlučiteľné vyhodnotenie ani neaktuálny kurz nesmú zapnúť „Pridať do BetTrackera“. Ledger podmienky overuje nezávisle od klienta. Odkaz na stávkovku sa berie výhradne z `deep_link.event_url`; staré `event_link` sa nepoužíva ako náhrada.

## Optimalizátor vkladov (`static/optimizer.js`)

Peniaze v centoch. Výplata nohy = `round(stake·price, 2)` (ako engine), garantovaný výsledok = `min(výplaty) − súčet vkladov`. Podporuje 2 až 4 nohy (`MAX_LEGS`; reálne trhy majú 2–3) a iba bázu `market_outcomes` (iné bázy – draw+OT, dnb/dc, intervaly – sa neoptimalizujú, UI ukáže iba prepočet enginu).

1. Zadaný vklad nohy sa drží ako kotva; ostatné nohy sa dopočítajú tak, aby sa výplaty vyrovnali, a potom sa pre každú sieť (÷10, ÷5, celé eurá) generujú susedné kombinácie (podlaha/strop každej nohy, nie nezávislé zaokrúhlenie).
2. Poradie: (0) kombinácia, ktorá sa zmestí do zostatkov, (1) pokrýva každý výsledok (každý vklad > 0), (2) kladný garantovaný zisk, (3) skutočné ROI po zaokrúhlení (rozdiely do `ROI_TOLERANCE_PP = 0,1 p. b.` sa berú ako rovnaké; hodnotu určuje používateľov príklad 9,01 € → 9 €, ktorý stojí ~0,05 p. b.; rozdiel voči najlepšiemu ROI je pri každom návrhu viditeľný. Oracle odporúčal 0,02 p. b. – vtedy by príklad zlyhal, preto ponechané. Pri integrácii zvážiť absolútny strop straty v €), (4) čistota súm (÷10 > ÷5 > celé eurá > centy), (5) najmenšia odchýlka od zadaného vkladu/rozpočtu.
3. Každý návrh nesie `profitable`; stratová kombinácia sa označí červene a nikdy sa nevolá arbitráž.
4. Vzájomne prepojené polia: zmena jednej nohy dopočíta ostatné (`linkedStakes`), každé pole je editovateľné.

Overené príklady (`optimizer.test.mjs` + `tests_redesign.py`): 9,01 € → protinoha 9 €; 17,25 € sa neprezentuje ako ideál, ale ako najbližšia čistá kombinácia; 20 € pri 2,10 / 2,05 ponúka kombinácie ÷10, ÷5 aj celé eurá s vypísanými výplatami; pri 2,02 / 2,03 (teoretické ROI ≈ 0,25 %) zaokrúhlenie ničiace zisk nikdy nie je „ziskové“; 36 kombinácií 6 prípadov (2 aj 3 nohy) sa zhoduje s `allocation_presentation` na 0,01 p. b.

## Testy

```
python -m surebet.inspector.redesign.tests_redesign   # optimalizátor vs engine + JS testy (node)
python -m surebet.inspector.redesign.tests_bettracker
python -m surebet.inspector.redesign.tests_admin_mock
python -m surebet.tests                               # zahŕňa všetky tri
```

JS testy: `static/{optimizer,arbitrage_model,admin_model,bettracker}.test.mjs` (`node <súbor>`). Overené Python 3.11 aj 3.14.

## Spustenie a zastavenie preview

```
cd /private/tmp/surebet-app-redesign-20261209
~/Projekty/surebet-scanner/venv/bin/python -m surebet.inspector.redesign --port 18795 --data-dir /tmp/surebet-redesign-data
# voliteľne skutočná administrácia read-only cez tunel: --upstream http://127.0.0.1:18790
```

Zastavenie: `Ctrl-C` (alebo `pkill -f surebet.inspector.redesign`). Porty 18790 (tunel na produkciu) a 18793 (starý zamietnutý preview) sa nemenia. Scenáre na vizuálne testy: `GET /__preview/scenario?name=normal|empty|slow|error`.

## Integrácia do aplikácie (návrh)

Prefix `surebet/inspector/redesign/` je pod povoleným koreňom `surebet/` (`web.py` `UPDATE_ALLOWED_TOP`). Pri integrácii: Inspector servuje `static/` namiesto starého frontendu, `/api/app/arb` nahradí priamy `Lane.view()` s doplnenými poľami vyššie, BetTracker obchod sa presunie do perzistentných dát Inspectora. Frontend neobsahuje logiku konkrétnej stávkovky okrem farieb/názvov v `core.js` `BOOKS`.

### Aktuálne príležitosti a archív

- `tracker` a `upstream` čítajú aktuálnu PRE-MATCH ponuku len z `/api/app/current`; demo ostáva na `/api/app/arb`. Obálka vyprší 30 s po `as_of`, každý riadok aj skôr podľa vlastných termínov. Nedostupná snímka alebo expirácia všetkých riadkov nie je prázdna ponuka. Bez natívnych názvov alebo validovaného `deep_link` zo zdroja UI tieto údaje nedoplní z normalizovaných údajov alebo surového `link`.
- Archív v `upstream` (`#/arbitraz/archiv`) je len na čítanie. `/api/arb/history/browse` filtruje a radí skupiny v backendovej snímke; `410` obnoví prvú stranu, `413` vyžiada užší filter, `503` zobrazí nedostupnosť. Detail a prechody používajú `/group?stable=1` a `/episode`; pokračovanie skupiny používa serverový `gep` kurzor bez `stable`. Vyžaduje integračný transport `f82cc66` alebo následníka.
- Aktuálne v režimoch `production` a `upstream` zobrazuje kandidátov oddelene cez read-only `GET /api/arb/pending` (Inspector `11d722d` alebo novší). Kandidáti sú iba PRE-MATCH, vždy označení „Neoverené“, bez detailu, odkazov, vkladov či pridania do BetTrackera; platia rovnaké filtre a radenie, nie skóre zhody. Nedostupnosť tohto čítania neovplyvní zoznam publikovaných príležitostí.
- Archív začína filtrom „Ukončené (bez aktívnej)“. `/api/arb/history/browse?state=ended` na rozdiel od názvu stavu epizódy znamená celú skupinu bez aktívnej epizódy, vrátane prerušených; v staršom `/api/arb/history` sa rovnaký filter nazýva `terminated`.
- Aktuálne uvádzajú čas posledného skenu zo serverového `as_of` len pri platnej snímke; čas neznamená opätovné overenie kurzov. Na mobile je zoznam archívu prednostne viditeľný: ovládanie „Filtre archívu“ rozbalí všetky doterajšie filtre bez požiadavky. Akcia po `413` rozbalí filtre a zameria minimálne ROI; nový dotaz vyvolá až úprava.
- Pri zápise sa ešte pred POST uloží nemenné telo a identifikátor požiadavky v `sessionStorage` (oddelený režim demo/osobný). Po neistej odpovedi sa ponúka výhradne totožný POST aj po zmene alebo expirácii karty a obnove tabu. Potvrdenie vypíše sumy z uloženého tiketu. Zavretie tabu môže vymazať nezodpovedaný zámer; vtedy najprv skontroluj evidenciu. `upstream` neponúka zápis ani ručné úpravy zostatkov.

### Review Queue: XLSX v autorizovanom Inspectore

- Pôvodný `surebet/inspector/static/review.js` naďalej obsluhuje `/#/review` cez `renderReviewView()`. Autorizovaná obrazovka na tom istom origine môže použiť ten istý skript (`/api/review/ui.js`): `const unmount = window.mountReviewView(host)`. Pri odchode zavolať `unmount()`; neskorá odpoveď starého náhľadu sa ignoruje, rozbehnutý serverový zápis sa tým neruší.
- Náhľad nič nezapisuje. Explicitné potvrdenie posiela presne zobrazený súbor, autora, `confirm=1` a jeho `import_hash` ako `expected_hash`. Chýbajúci hash server odmietne (overené s `d9ef9bacc45d1882e0fa77c30685488e92669dfc`). Mount neudeľuje oprávnenia a nepatrí do `--upstream`: sprístupnenie v samostatnej administrácii vyžaduje autorizovanú same-origin integráciu, nie nový proxy zápis.

### BetTracker: kontrakt ledgeru a návrat

- `BetStore(path, now=time.time, *, resolve=None, legacy_path=None, demo=False)`. Osobný a demo súbor musia mať rozličné cesty; databáza kontroluje režim pri otvorení. `seed_demo()` zapisuje len do prázdnej demo databázy.
- `resolve(key, original_first_seen, now)` dodá jediný aktuálny riadok z **necacheovaného** serverového finálneho snapshotu. Chýbajúci/odvolaný/neskorý riadok → `422 not_actionable`. Identita tiketu je finálny `key` + pôvodný `first_seen` bez zaokrúhľovania. Ledger kontroluje čas po načítaní aj pred rezerváciou; Scanner a ledger nezdieľajú transakciu.
- Resolver beží počas `BEGIN IMMEDIATE`, aby pred rezerváciou znovu prečítal autoritatívny stav a opakovanie už uloženého tiketu ho obišlo. Použiť iba ohraničené čítanie lokálneho `scanner_state_path`, nie HTTP ani vzdialený filesystem; pomalý resolver blokuje ostatných zapisovateľov.
- Klient posiela zobrazený `opportunity` vrátane `raw.legs` s presnými natívnymi identitami, kurzmi a poradím. Ide len o očakávania. Ledger archivuje serverový snapshot, nie klientsky. Výplatu pre zadané vklady určí existujúci `allocation_presentation`; potrebuje explicitný serverový `canonical_market` (nie preložený `market`, kľúč príležitosti ani Scanner `basis`). Podporuje iba dokázaný `market_outcomes` s garantovaným ziskom aspoň 0,01 €. Iný model → `422 unsupported_payout_basis`.
- `add_bet(payload)` vracia `(bet, created)`. `client_request_id` identifikuje obsah celej požiadavky: rovnaký kľúč a rovnaké dáta vrátia pôvodný tiket v jeho aktuálnom stave bez čítania Scannera a bez nového účtovného pohybu; odlišný obsah → `409 idempotency_conflict`. Staré importované kľúče bez pôvodného obsahu nemožno bezpečne zopakovať; klient načíta históriu, nezakladá náhradný tiket. Osobný shortfall → `422 insufficient_balance` s `shortfalls`; prečerpanie je len demo.
- Ručné vyhodnotenie vyžaduje `confirmed: true` a výsledky všetkých nôh v poradí tiketu. `won` použije uloženú výplatu; môže dostať explicitnú skutočnú hrubú sumu v `actual_payout_eur`. `lost` = 0 €; `void`/`refunded` = vklad. Explicitné sumy musia byť presné nezáporné eurocenty, rozporná suma odmietne celú dávku. Účtovný záznam zachová `payout_eur` a `actual_payout_eur` osobitne, `actual_payout_manual` odlíši ručný vstup. Opakovanie rovnakých efektívnych výsledkov a výplat nič znova nepripíše. Zrušenie čakajúceho tiketu iba uvoľní rezerváciu.
- **Migrácia:** zastaviť starý JSON writer. Zálohovať pôvodný `tracker.json` a zvoliť režim databázy. Integračný proces jednorazovo otvorí nový `BetStore(..., legacy_path=...)`; import zostatkov, tiketov, pohybov a identifikátora `tracker-json-v0` s SHA-256 prebehne v jednej transakcii. Overiť zostatky, všetky čakajúce rezervácie a históriu. Zdrojový JSON sa nemení; zlyhaný import možno zopakovať po oprave príčiny, úspešný import s tým istým zdrojom nič nepridá. Nikdy nespúšťať starý a nový writer súčasne.
- Import nezaokrúhľuje účtované sumy: zostatky a pohyby musia byť v celých eurocentoch (historické záporné saldo je prípustné). Každý tiket musí mať v audite príslušnú rezerváciu a podľa stavu aj vyhodnotenie alebo zrušenie pre každú svoju stávkovku. Aj keď konečné saldo sedí, import sa odmietne, ak pohyb nesedí s tiketom, vkladom alebo skutočnými výplatami.
- **Rollback:** vypnúť BetTracker/router a ponechať SQLite aj zálohy. Obnovenie modulu nad tou istou DB zachová nové zápisy. Historický JSON je stav pred migráciou, **nie bezstratový rollback po nových stávkach alebo zmenách zostatku**. Na návrat po zápisoch treba overený spätný export; tento ledger ho nerobí. Zálohovať cez SQLite backup API alebo kópiou DB pri zastavenom writeri.

## Známe limity (preview)

- Skutočné logá stávkoviek v repozitári nie sú; štítky sú text vo farbách značky. Treba dodať licencované SVG/PNG (`static/logos/<kľúč>.svg`).
- Náhľad JS môže zaokrúhliť polcent inak než `allocation_presentation` (Python `round`). Evidencia používa výhradne serverový výpočet výplaty; klientsky prepočet je audit, nie autorita.
- Poll príležitostí prepočíta návrhy vkladov pri zmene kurzov, ale zadané vklady používateľa nemení.
- `GET /__preview/scenario` je len vývojová pomôcka preview (mení stav bez Origin kontroly) – do produkcie nepatrí.
- Relácie ARCH (01a24330…) a Matcher (01a25006…) neboli pri odovzdaní dostupné cez `write agent://…` („is not running“); odovzdanie je preto tento dokument + vetva.
