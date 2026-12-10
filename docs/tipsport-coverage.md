# Tipsport: automatický zber pokrytia (coverage)

Jeden lokálny proces `python -m surebet.tipsport_dashboard` spája párovanie rozšírenia,
aktívny zber LIVE aj PRE-MATCH zápasov a ich detailov, prehľad, diagnostiku a validačné
behy. Zber sa nespustí otvorením stránky ani popupu: vyžaduje výslovný **Start** v paneli,
v reálnom režime aj spárované rozšírenie 0.7.0. Prijaté dáta drží `CoverageStore` v pamäti procesu;
`/overview` ich ukazuje a scanner ich číta cez sekvenčný export `tipsport-coverage/2`.

Scanner export je samostatné rozhodnutie: po Starte je vypnutý a zapína sa výslovne
v paneli. Provider pri vypnutom alebo chýbajúcom `scanner_export` kurz odmietne
(fail-closed). Nečerstvý alebo nepotvrdený LIVE zdroj sa nepoužije.

> Verejné `POST /coverage/ingest` neexistuje: `Outbox` doručuje dávky úložisku v tom istom
> procese. Pasívny `/ingest` patrí iba rozšíreniu a `/snapshot` scanneru.
> Produkčný zber nie je overený proti skutočnému Tipsportu; reálny beh spúšťa používateľ.
> Podmienky používania Tipsportu zakazujú použiť obsah mimo rozhrania stránky bez písomného
> súhlasu. Panel pre reálny Tipsport neoveruje autorizačný JSON; Start je zodpovednosť
> používateľa, ktorý musí mať na také použitie oprávnenie. Bez toho beží iba lokálny mock.
> Prehľad spustenia je v [tipsport-spustenie.md](tipsport-spustenie.md).

## Moduly

| Modul | Úloha |
|---|---|
| `surebet/tipsport_dashboard/__main__.py` | jediný vstupný bod: controller, zberač, `CoverageStore`, mostík, pasívny receiver a Waitress na 127.0.0.1 |
| `surebet/tipsport_dashboard/browser_source.py` | `TipsportController`: párovanie, Start/Stop, nastavenia, exportná brána, vlastná karta, beh zberača |
| `surebet/tipsport_dashboard/web.py` | panel, API a bezpečnostná brána všetkých trás |
| `surebet/tipsport_feed/collector.py` | zber: REST vlákna, push odbery, `Outbox`, STOP marker; bez vlastného CLI |
| `surebet/tipsport_feed/coverage.py` | protokol `coverage/1`, cesty REST, prevod odpovedí na záznamy, `CoverageScheduler` |
| `surebet/tipsport_feed/rate_governor.py` | `RateGovernor` (REST req/s), `SlotGovernor` (počet push odberov), `GovernorStore` |
| `surebet/tipsport_feed/coverage_store.py` | `CoverageStore` v pamäti panela: zlúčenie dávok, súhrn, filtre, export |
| `surebet/tipsport_feed/overview_page.py` | stránka `/overview` (`OVERVIEW_PAGE`) |
| `surebet/tipsport_feed/sub_manager.py` | LIVE push odbery LMJPID a vlastné LE/LMEG namespaces; REST ide cez spoločnú bránu guvernéra |

## Čo sa zbiera

Plánovač vyberá úlohu s najväčším súčinom `váha × oneskorenie` (úloha, ktorá ešte nikdy
nebežala, má prednosť). Pri chybe dostane úloha exponenciálny backoff 15 s – 900 s.

| Úloha | Požiadavka | Interval |
|---|---|---|
| `sports` | `GET /rest/offer/v6/sports` (navigačný strom) | 30 min |
| `offer` | `POST /rest/offer/v2/offer?limit=75` pre supersport, pri neúplnej odpovedi aj pre jeho súťaže | 15 min |
| `live_catalog` | `POST /rest/offer/v1/live/event-groups/matches` (katalóg LIVE trhov) | 10 min |
| `live_lists` | `GET …/live/in-play/entities` + `GET …/live/in-play/event-groups/odds` | 5 min audit pri vlastnom prehľade `CURRENT`, inak 20 s |
| `live_detail` | `GET /rest/offer/v3/live/matches/{id}/patches?withEventTables=true&ticketBuilderId=1` | 60 s, nepreferovaný šport 180 s (pozastavené, kým je push odber `CURRENT`) |
| `prematch_detail` | `GET /rest/offer/v3/matches/{id}` | 1 min do 1 h pred začiatkom, 3 min do 6 h, 10 min do 24 h, inak/bez času 30 min |

Prednostná obnova predbieha bežné úlohy; žiadosť počas rozpracovanej obnovy ostáva platná.
Nepreferované športy majú polovičnú váhu. `queue.demand_rps` meria REST rýchlosť potrebnú na
dodržanie intervalov (bez pozastavených úloh); pri nedostatku kapacity rozhoduje váha × oneskorenie.
Zmena cien v ponuke tiež uprednostní celý PRE-MATCH detail. Scannerovú žiadosť prenesie
odpoveď panela na najbližšiu dávku; zberač neposiela ďalšie požiadavky mimo guvernéra.
Nastavenie `Preferované supersporty` určuje zvýhodnené športy (predvolene športy podporované
scannerom); prázdny zoznam vypne zvýhodnenie, nie zber ostatných športov.

`/overview` zobrazuje stav a verzie vlastného prehľadu, počet LIVE bez push detailu,
úplnosť PRE-MATCH detailov a prekročené termíny. Karta Fronta porovnáva `demand_rps`
s aktuálnou REST rýchlosťou; nedostatok kapacity aj nepokryté LIVE detaily sú varovanie.
Karta Chyby ukazuje okrem počítadiel aj posledných 20 chýb (`status.recent_errors`: čas,
druh `http`/`parse`/`job`, metóda a cesta alebo kľúč úlohy). HTTP odpoveď iná ako `200`/`404`
sa zapíše aj do logu. Na konci behu zberač zaloguje jeden súhrnný riadok
(`zberač skončil: …`: požiadavky a kódy, rýchlosť, fronta, pokrytie, push, chyby, odoslané
záznamy), takže výsledok ostane aj po zastavení behu.

- Ďalšia strana ponuky sa nedomýšľa. Ak má supersport v odpovedi menej zápasov než
  `matchesTotalCount`, zberač ho rozdelí na súťaže. Ak ostane neúplná aj súťaž, zostane v
  `catalog.incomplete` a na `/overview` ako „Neúplné ponuky“.
- Odpoveď ponuky s prázdnym `offerSuperSports: []` je platná prázdna ponuka, nie chyba
  parsera (reálne pozorované, zistenie 60; príčina nepotvrdená): úloha je úplná, počíta sa
  v `catalog.empty` a jej predtým videné zápasy sa po dvoch takých odpovediach vyradia ako
  pri každej úplnej ponuke. Chýbajúce alebo nie-poľové `offerSuperSports` ostáva chybou.
- LIVE je jednosmerný: zápas z LIVE prehľadu stráca PRE-MATCH úlohu a oneskorený PRE-MATCH
  detail ho neprepíše. Chýbajúci zápas v súvislom vlastnom LE dokumente sa odstráni hneď;
  v REST zálohe až po dvoch zoznamoch za sebou. Odpoveď detailu 404 tiež znamená
  `MATCH_ENDED`; PRE-MATCH chýbajúci v dvoch úplných ponukách alebo 3 h po začiatku = `DELISTED`.
- Push odbery (`SubscriptionManager`, natívny `LM {patch, version}`) dostávajú najprv
  preferované športy, potom zápasy s najviac trhmi v detaile a podľa začiatku. Rebalans
  beží každých 60 s; odmietnutý namespace sa v tom istom behu už neprihlási a zápas
  sa vráti k REST detailu. Výnimkou je HTTP 429: po pauze sa odber obnoví.
  Odmietnutie konkrétneho zápasu neznižuje strop kapacity.

Zberač má vlastný perzistentný LE/LMEG engine (nastavenie **Prehľad**, predvolene zapnuté),
nezávislý od otvoreného detailu. Po medzere verzií alebo strate socketu sa prehľad zneplatní
a obnoví REST snímkou; odpoveď vyžiadaná pred novým pripojením/stratou sa zahodí. `CURRENT`
vyžaduje oba pripojené namespaces a súvislé dokumenty. Export potvrdzuje iba stav už celý
odovzdaný do Outboxu a prijatý úložiskom v dávke `drained: true`, nikdy globálny čas zberača.
`44/` alebo serverové `41/` prepne prehľad do konečného `REFUSED`: REST zoznamy pokračujú,
no ich kurzy nemajú push dôkaz čerstvosti. Vypnutie prehľadu v nastaveniach zruší vlastné
LE/LMEG a uvolní ich dva namespace sloty.

## Guvernér rýchlosti a slotov

Všetky REST požiadavky (zberač aj `SubscriptionManager`) idú cez jeden `RateGovernor`.
Stav sa ukladá do `{state-dir}/governor-{host}.json`, pre každý host zvlášť.

- Tempo `auto` (predvolené): štart na vyššej z hodnôt 2,0 req/s a posledná zdravá
  rýchlosť, strop **Maximálne tempo** (predvolene 4,0; v paneli najviac 10). Za každé 30 s
  okno s aspoň `min(20; polovica kapacity okna)` požiadavkami, v ktorom polovica požiadaviek
  čakala na guvernéra (dopyt je vyšší než rýchlosť), bez chýb a bez nárastu latencie sa
  rýchlosť zvýši o `max(0,5 req/s; 10 %)` (nábeh podľa Fortuna pacera, zistenie 60):
  4,0 req/s za ~2 min. Minimum škálované s rýchlosťou bráni zaseknutiu po znížení.
- Chyby nad 5 % alebo p95 latencie nad `max(3 × základná p50, základná p50 + 1 s)`:
  zníženie na 70 % a 15 min bez rastu. Zapamätaný limit (`limit_rate`) platí 7 dní a strop
  je potom 90 % z neho.
- `429`: brzda, nie STOP. Pauza je `min(900, max(5, Retry-After))` sekúnd; `Retry-After` je
  krátke ASCII číslo sekúnd, pri chýbajúcej alebo neplatnej hlavičke 60 s. Automatické tempo
  sa na začiatku pauzy zníži na polovicu, počas tej istej pauzy už nie; ručné tempo sa
  nemení. Po pauze REST požiadavky aj odmietnuté push odbery vrátane prehľadu pokračujú.
  Opakované `429` nevytvoria STOP marker ani naučený limit rýchlosti.
- `403`: okamžitý STOP `HTTP_403` a marker. Žiadne obchádzanie, rotácia ani maskovanie.
- Ručné tempo N: pevná rýchlosť bez rastu aj poklesu; `429` iba pozastaví zber na pauzu,
  `403` ho zastaví rovnako ako v režime `auto`.
- `SlotGovernor` (nastavenie `auto`, najviac `Maximálne detailné odbery`): štart na vyššej
  z hodnôt 14 (overená kapacita jedného spojenia) a posledný zdravý počet, vždy v rámci
  stropu. Panel dovoľuje najviac 16 namespace odberov; pri zapnutom prehľade najviac 14
  (LE/LMEG zaberajú dva). +4 za zdravé 10 min okno, ak boli všetky sloty obsadené.
  Reconnect, strata aktualizácií alebo menej než 98 % odberov `CURRENT` = zníženie na 75 %
  a hodinu bez rastu. Panel má pevne jedno fyzické spojenie a 16 namespaces
  (`docs/tipsport-capacity-test.md` §11), teda 14 detailných LMJPID odberov popri LE/LMEG.
  Tieto stropy sa v paneli nedajú prestaviť. Nastavenie odberov `0` vypne detailné
  push odbery, nie vlastný prehľad.

Správca podporuje pevný `ManagerConfig.max_connections`. LE/LMEG zaberajú dva namespaces
na tom istom spojení; prísny režim odmietnuté namespaces (`44/`, serverové `41/`) znova
neprihlasuje. Spätné volania prehľadu bežia mimo zámku správcu.

## STOP marker a terminálne chyby

Iba `HTTP_403` a `PUSH_HANDSHAKE_REJECTED` zapíšu `{state-dir}/STOPPED-{host}.json`.
Kým súbor existuje, ďalší Start skončí chybou
`zber je zastavený (…); po preverení príčiny zmaž …` a panel vráti 409. Pokračovanie je vždy
rozhodnutie človeka; marker nikdy nemaže automat ani test. `HTTP 429` marker nikdy
nevytvorí. Odpojenie mostíka, zatvorenie vlastnej karty, odchod z pôvodu alebo reštart
service workera ukončí beh chybou (`BRIDGE_LOST` a pod.) bez markera a bez automatického
opakovania.

| Stav panela | Význam |
|---|---|
| `STOPPED` | používateľský Stop alebo normálny koniec |
| `ERROR` | terminálna chyba (403, odmietnutý handshake, strata mostíka/karty, interná chyba); automatická obnova neexistuje |

Po Stop aj po terminálnej chybe sa scanner export vypne. Nový Start vyčistí pamäťové
pokrytie aj Raw LRU a vytvorí novú identitu úložiska; validačné behy a referencie
v `--storage` ostávajú.

## Spustenie

```bash
./venv/bin/python -m surebet.tipsport_dashboard --port 8765 --storage /tmp/surebet-tipsport-dashboard
```

Panel otvor na `http://127.0.0.1:8765/`. Flask + Waitress počúva iba na loopbacku a nemá
prepínač verejného hosta. `--state-dir` (predvolene `~/.surebet/tipsport-coverage`) drží
naučené limity a STOP marker a musí prežiť reštart. `--record` a `--history` zostávajú
podporované pre pasívny feed; nie sú archívom aktívneho pokrytia.

1. V **Browser** spáruj rozšírenie 0.7.0: vlož Extension ID, skopíruj jednorazový token do
   popupu, nastav Receiver URL a ulož. Token server drží iba v pamäti; po reštarte panela
   sa páruje znova. Presný pôvod `chrome-extension://<id>` aj `X-Tipsport-Token` sú povinné.
   Lokálny RemoteHub číta rámce cez JSON `POST /bridge/frame`; konzumujúci GET neexistuje.
   Príkazové POST odmietajú cudzie browser požiadavky aj podľa `Sec-Fetch-Site`.
   `POST /bridge/next` nesie JSON `run_id` a `command_id` aktuálneho Startu. Starý
   handshake aj rozbehnutý poll po zmene behu dostanú 409 bez prevzatia session či pokynov;
   udalosti neznámej/starej session nesmú ukončiť nový mostík.
2. Nastav tempo, odbery a prehľad, zaškrtni potvrdenie a stlač **Spustiť zber**; potvrď dialóg.
3. Rozšírenie otvorí jednu neaktívnu vlastnú kartu `/live`, vypne jej zahadzovanie a spustí
   v nej mostík. Pasívny debugger túto kartu ignoruje; bežné karty používateľa ostávajú bez
   zmeny. Karta musí zostať otvorená a na pôvode Tipsportu.
4. Panel prejde `STARTING` → `RUNNING`; počas 429 pauzy ukazuje `PAUSED`. Kontroluj
   `/overview`, chyby a skutočné pokrytie.
5. **Zastaviť a zavrieť vlastnú kartu** zastaví zberač aj mostík a zavrie iba kartu
   vytvorenú týmto behom. Popup vie Stop aj pri nedostupnom paneli. Ručné zatvorenie
   vlastnej karty, odchod z pôvodu alebo reštart service workera beh ukončí chybou.

| Nastavenie | Predvolené / hranice |
|---|---|
| Tempo | `auto`; ručne 0,2–10 req/s |
| Maximálne tempo | 4 req/s; povolené 0,2–10 |
| Detailné push odbery | `auto`; ručne 0–16, oreže sa na maximálne odbery |
| Maximálne detailné odbery | 14 pri zapnutom prehľade, najviac 16 bez neho |
| Prehľad (LE/LMEG) | zapnutý; zaberá dva namespace sloty |
| REST pracovníci | 4; povolené 1–8 |
| Preferované supersporty | najviac 20 celých ID |

Mock, bez Chrome a bez Tipsportu:

```bash
./venv/bin/python -m surebet.tipsport_dashboard --mock --port 8775 \
  --storage /tmp/surebet-tipsport-mock --state-dir /tmp/surebet-tipsport-mock-state
```

Mock má predvolene 20 LIVE a 200 PRE-MATCH zápasov; `--mock-live`, `--mock-prematch`,
`--mock-rate-limit`, `--mock-retry-after`, `--mock-offer-cap` a `--seed` menia iba mock.
Aj v mocku treba výslovný Start; párovanie je voliteľné. Produkčný `--state-dir` sa na
skúšky nepoužíva.

### Prvý reálny beh — spúšťa iba používateľ

1. Otvor panel, spáruj rozšírenie a spusti Start. Pre reálny Tipsport nie je potrebný
   autorizačný JSON ani samostatný receiver s `--bridge`; autorizácia patrí iba kapacitnému
   rebríku (pozri nižšie).
2. Over `LIVE prehľad: CURRENT`, číselné potvrdenie, `LE`/`LMEG` verzie a skutočný rozdiel
   `live_coverage.uncovered`/`completeness.live.detail_uncovered`.
3. Pri odmietnutí `44/` alebo serverovom `41/` má prehľad ostať `REFUSED` bez ďalšieho
   pokusu. Pri `403` alebo odmietnutom handshaku beh skončí `ERROR` a vznikne `STOPPED-{host}.json`;
   marker nemaž automaticky a rovnaký pokus neopakuj.
4. Čas, počty a prípadné odmietnutie zapíš na koniec `docs/tipsport-observations.md`.
   Lokálny mock ani E2E nie je dôkaz prijatia vlastných LE/LMEG skutočným Tipsportom.

Simulácia limitu v mocku: `--mock-rate-limit 2 --mock-retry-after 1` pri ručnom tempe 5
a maxime 10 vyvolá `429`, pauzu a pokračovanie bez markera. Kapacitný rebrík má vlastné pravidlá:
`429` tam zostáva STOP, lebo znehodnocuje meranie; `--confirm-authorized`, čerstvý zoznam
zápasov a autorizačný JSON sa nemenia. Mostík pre rebrík priprav cez panelový Start
s `slots=0`, `max_slots=0`, `overview=false`, aby panel nespotreboval vlastné odbery;
čerstvé pasívne `/snapshot` ID získaj zo samostatnej sledovanej LIVE karty. Podrobný postup
je v [tipsport-capacity-test.md](tipsport-capacity-test.md).

## Panel: dáta, API a export

| Rota | Význam |
|---|---|
| `GET /coverage` | súhrn: stav zberača (`connected` do 10 s od poslednej dávky), `totals`, `sports`, `completeness` |
| `GET /coverage/matches?super_sport=&kind=all\|live\|prematch&q=&limit=200&offset=0` | riadky zápasov s hlavným trhom a vekom zdrojov (`limit` 1–1000, `q` ≤ 100 znakov) |
| `GET /coverage/match?id=` | všetky trhy zápasu a posledné zmeny kurzov |
| `GET /coverage/export?since_seq=&store=&kind=&super_sport=&limit=2000` | sekvenčný kontrakt `tipsport-coverage/2`, limit 1–5000 |
| `POST /coverage/refresh` | `{"match_ids": [1, 2]}`: prednostná obnova existujúcich LIVE aj PRE-MATCH zápasov; 409 pri vypnutom exporte |
| `GET /overview` | stránka prehľadu |
| `GET /odds`, `/prematch`, `/changes`, `/catalog`, `/status`, `/snapshot`, `/diagnostika` | pôvodné diagnostické čítania pasívneho feedu |

`/` je nový panel; pasívny `/ingest` a `/ingest-measure` prijímajú iba spárované
rozšírenie. `POST /coverage/refresh` prijme iba lokálny pôvod bez `Origin` a JSON. Prednostná
obnova neznamená dôkaz čerstvosti ani push kontinuitu. Verejný `POST /coverage/ingest`
neexistuje.

Panel stránkuje trhy po 40/80/120/200 (predvolene 80) a výbery v otvorenom trhu po 80;
výsledky validácie po 100 a ich API limit je najviac 200. **Raw dôkazy** sú sanitizovaná
natívna odpoveď, cesta, HTTP stav, čas a parsované trhy z toho istého získania; drží ich iba
pamäťové LRU s 300 zápasmi a 64 MiB, nie trvalý archív. Odkaz „Otvoriť v Tipsporte“ používa
iba zachytenú natívnu URL, nikdy odhadnutý slug.

**Overiť** vykoná samostatný PRE-MATCH GET cez ten istý mostík a guvernér. Výsledok nesie
`transport: "cez mostík"` (v mocku `lokálny mock`); nie je to nezávislý sieťový transport
a nenahrádza pôvodný zachytený pár. LIVE nemá nezávislú projekciu: výsledok je
`REFERENCE_UNAVAILABLE`, pretože by duplikovala LMStream. Import referencie povoľuje iba
`LOCAL_HAR`, `MANUAL` a `WEB_UI`; `BROWSER_REST` a `INDEPENDENT_REST` prideľuje server, takže
ich volajúci nesmie podvrhnúť.

**Tests** má osem testov (discovery, snapshot, batching, parser, websocket, freshness,
browser, e2e) v režime OFFLINE alebo BROWSER. OFFLINE používa historické fixtures a izolované
podprocesy bez Telegramu; nepreukazuje dnešnú ponuku. BROWSER hodnotí len zachytené páry
a stav aktuálneho zberu a nespúšťa priame Python požiadavky na LIVE Tipsport (Cloudflare 403).
Referenčná projekcia je nezávislá od produkčného parsera, nie od zachytenia tej istej natívnej
odpovede. Discovery bez úplného nezávislého katalógu ostáva `INCONCLUSIVE`;
cena alebo dostupnosť v asynchrónnom či neznámom čase je tiež `INCONCLUSIVE`, aj keď sú ceny
zhodné. Známa strata položky, duplicita alebo neplatná identita je `FAIL`. Žiadne falošné
`PASS`. Výsledky sa
ukladajú atómovo do `run-*.json` a `references.json`, exportujú ako JSON/CSV a beh prerušený
reštartom procesu sa pri obnove označí `INCONCLUSIVE`.

## Zlúčenie v CoverageStore

Úplný záznam (`complete=True`, detail alebo push) nahradí trhy zápasu; záznam zo zoznamu iba
dopĺňa a nemení názvy trhov z detailu. Starší záznam z rovnakého zdroja sa ignoruje; úplný
LIVE dokument s nižšou verziou, než má zápas uložená, sa ignoruje bez ohľadu na zdroj
(oneskorený REST detail neprepíše novší push). `usable` má iba LIVE zápas s push odberom
v stave `CURRENT` pri pripojenom zberači, a to len keď aktuálny úplný dokument aj prijatý
push majú presne verziu z mapy odberov a číselný `confirmed_at`. Zoznamy a REST detaily
nemajú dôkaz kontinuity, preto nikdy nie sú `usable`. Neplatná dávka (chýbajúca `version`
pri úplnom zázname, nesprávne typy známych `meta` polí) sa odmietne celá bez čiastočného
zápisu; `Outbox` ju dostane ako chybu a potvrdenia prehľadu obnoví až ďalšia platná dávka.

Zdroj `overview` má vlastný dokument trhov, ktorý nikdy neprepíše úplný detail.
Jeho kontinuita platí až po prijatí celej dávky (`drained: true`) pri `CURRENT`;
nedrénovaná dávka neposunie čas potvrdenia. Scanner pre LIVE používa výhradne
`collector.overview.confirmed_at` alebo rovnakoverziové `collector.push_confirmed_at`,
nie globálny čas dávky. Pri nečerstvom zberači sa potvrdenia neexportujú.

Pri strate prehľadového záznamu vo fronte alebo odmietnutej dávke sa potvrdenie
prehľadu vypne až do opätovného zaradenia celého dokumentu. Ďalšia strata počas obnovy
ju zneplatní znova; prázdna fronta sama osebe nie je dôkaz úplnosti. Odpoveď dávky vracia
aj identitu `store`: po resete úložiska (nový Start, prepnutie exportu) `Outbox` znovu
pošle prehľad aj nezmenené push dokumenty a klientske kurzory padnú. Po reštarte panela
je export vypnutý a identita úložiska nová; scanner načíta nový základ až po novom Starte
a výslovnom zapnutí exportu. Chybný rámec zneplatní engine aj staršie rozpracované REST
snímky; samotný ping ho neobnoví. Reset odtlačkov aj zaradenie celého dokumentu sú serializované spolu, aby ich
starší rozpracovaný REST snapshot nemohol deduplikáciou preskočiť. Čas snímky sa odoberá
až pod zámkom dokumentu, takže oneskorený REST nemôže prepísať novšiu snímku starou cenou
s novým potvrdením. Platné vedľajšie udalosti ako `LEDC` sa ignorujú; chybný JSON alebo
obálka kontinuitu zneplatnia.

Export `tipsport-coverage/2`:

```json
{"schema": "tipsport-coverage/2", "store": "a12bc34de567", "scanner_export": true,
 "reset": true, "next_seq": 42, "more": false, "generated_at": 0.0,
 "collector": {"connected": true, "age_s": 0.4, "instance": "collector-1",
   "overview": {"since": 0.0, "confirmed_at": 0.0}, "push_confirmed_at": {"1": 0.0}},
 "matches": [{"match_id": 1, "seq": 41, "kind": "live", "markets": [{"event_id": 2,
   "event_group_id": "WINNER_3W-1/1", "type": "WINNER_3W-1", "name": "Výsledok zápasu",
   "label": null, "updated_at": 0.0, "selections": [{"opp_id": 3, "label": "1",
     "name": "Domáci", "odd": 1.85, "betting_enabled": true, "updated_at": 0.0,
     "prev_odd": null, "changed_at": null}]}],
   "overview": null, "usable": true, "sources": {"push": 0.0}}],
 "removed": [{"match_id": 4, "reason": "MATCH_ENDED", "seq": 42}]}
```

Prvý dopyt vynechá `since_seq` a `store`; ďalší odovzdá vrátené `next_seq` a `store`.
Pri `more` pokračuje rovnakým spôsobom. `reset` znamená vyprázdniť klientsku cache
(nový store, prepnutie exportu alebo kurzor starší než uchované tombstony). `FILTERED`
odstraňuje zápas, ktorý prestal spĺňať filter; `PRUNED` odstraňuje fyzicky zmazaný zápas.
Poradie zmien určuje `seq`, nie hodiny. Samotný posun push `confirmed_at` nemení `seq` zápasu.

Pri vypnutom `scanner_export` ostáva JSON diagnosticky čitateľný: `matches` majú
`usable=false`, potvrdenia push aj prehľadu chýbajú a `scanner_export` je `false`. Zapnutie
aj vypnutie mení exportnú identitu, takže ďalší export je `reset: true` a nesie celý základ;
žiadna stará klientska cache sa nesmie použiť. Diagnostické čítania (`/coverage`,
`/coverage/matches`, `/coverage/match`, `/overview`) vidia skutočný stav aj pri vypnutom
exporte.

Fronta obnovy prijme 1–200 ID, drží najviac 500 a do jednej odpovede dávky vráti najviac
50 ID v poli `refresh`; žiadosti staršie než 120 s zahodí. Pamäťové úložisko je
ohraničené: 20 000 zápasov, 200 zmien na zápas, skončené zápasy 10 min, PRE-MATCH 3 h po
začiatku, zápas bez aktualizácie 6 h.

## Napojenie scannera

Do existujúceho `PROVIDERS` pridaj `tipsportsk` pre PRE-MATCH; `TIPSPORT_SK_LIVE=1`
zapína LIVE. Obe vetvy čítajú `TIPSPORT_SK_LIVE_URL` (predvolene `http://127.0.0.1:8765`).
Po zmene `.env` reštartuj scanner; po zmene Python časti aj panel.

| Nastavenie | Predvolené | Význam |
|---|---|---|
| `TIPSPORT_SK_MARKETS` | `h2h,h2h_regtime,dc` | povolené rodiny trhov v scanneri, nie obmedzenie zberu |
| `TIPSPORT_SK_SEND_MAX_AGE_SEC` | `120` | najstaršia PRE-MATCH Tipsport noha pri odoslaní; `0` vypne obnovu aj túto bránu |
| `TIPSPORT_SK_INTERVAL_SEC` | `15` | interval čítania PRE-MATCH exportu |
| `TIPSPORT_SK_REFRESH_NEAR` | `-1.5` | zisk kandidátov od ktorého sa vyžiada čerstvý detail |

Provider odmietne obal bez presne `true` `scanner_export` a vyčistí kurzor; obnovenie po
zapnutí načíta celý základ, nie delty. LIVE používa čas konkrétneho rovnakoverziového push
odberu alebo potvrdeného LE/LMEG dokumentu. Novšia kvóta vyhrá; pri zhode času má prednosť
karta. Výpadok zberača odstráni jeho LIVE kurzy zo scannera, nie historické dáta zo store.
REST-only LIVE detail sa nikdy nepoužije na výpočet.

PRE-MATCH export ponechá staré kvóty pre kandidátsky prechod bez vekového filtra.
Pri starom Tipsport kandidátovi scanner pošle `POST /coverage/refresh` (rovnaké ID
najviac raz za 60 s); panel ho odovzdá plánovaču zberača. Odoslanie upozornenia počká na
čerstvú Tipsport nohu aj pri `--once` a vypnutom všeobecnom vekovom filtri. Zapnutie exportu
nezmení REST snímku na push-aktuálnu.

Mapovanie detailov vyžaduje sémantický `type`, zhodné strany, dostupné výbery a
konzervatívne rozpoznané názvy/štítky. Implementované, ale predvolene vypnuté rodiny
sú `totals,ah,btts,1h_h2h,1h_totals`; podporujú len príslušné futbalové trhy a čiary `.5`.
Futbalové totals nezapínaj bez potvrdených pravidiel 90 minút. Všetky nemapované trhy
ostávajú uložené a viditeľné v prehľade.

## Overenie

```bash
./venv/bin/python -m surebet.tests                       # vrátane tests_controller, tests_web, tests_validation, tests_runner
./venv/bin/python -m surebet.tipsport_feed.tests_collector  # cyklus zberu proti mocku, 403 marker, 429 pauza
./venv/bin/python -m surebet.tipsport_dashboard.e2e_dashboard  # Chrome for Testing iba proti localhost mocku
```

E2E overuje párovanie, Start/Stop, vlastnú kartu, 429/403, Raw a stránkovanie, validačný
beh aj export. Je to dôkaz lokálneho správania, nie kapacity ani kontinuity skutočného
Tipsportu. Reálny beh a jeho 15-minútové správanie overuje používateľ v bežnom Chrome.
