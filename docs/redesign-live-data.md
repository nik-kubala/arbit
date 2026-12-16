# Živý náhľad: kontrakt pre frontend

Len lokálne: `python -m surebet.inspector.redesign --port 18796 --upstream http://127.0.0.1:18790 --data-dir /tmp/surebet-live-preview-18796 --no-seed`. `18790` je existujúci autentifikovaný SSH forward na loopback Inspectora `8790` na proxmox2. Klient používa len relatívne URL na **18796**, nie tunel. Žiadne API heslo v prehliadači, CORS ani externý bind. Iný lokálny proces toho istého stroja má prístup: nepoužiť na zdieľanom nedôveryhodnom hoste. Ukážkový server na 18795 je oddelený.

Samotný `--upstream` nevytvorí `--data-dir` a neotvorí BetTracker ani lokálny Review Queue. Príznak `--no-seed` nie je podmienkou tejto ochrany. Režim ukážky bez `--upstream` naopak používa vlastný zapisovateľný adresár.

### Používateľský náhľad arbitráží

Otvorte [náhľad](http://127.0.0.1:18796/static/preview.html) v druhej karte vedľa pôvodného Inspectora. Náhľad nevyžaduje jeho reštart. Vo viditeľnej karte číta `/api/app/current` najviac raz za 10 sekúnd. Vyhľadávanie, zoradenie a filtre športu, stávkovky, výnosu a začiatku sa týkajú aktuálneho zoznamu. Archív vyhľadáva aj mimo načítanej strany a zobrazuje priebeh ukončených ponúk. Na mobile otvorí riadok detail so spätnou navigáciou.

Pre osobný náhľad s BetTrackerom spustite namiesto prvého príkazu:

```sh
python -m surebet.inspector.redesign --port 18796 --upstream http://127.0.0.1:18790 \
  --preview-tracker --data-dir "$HOME/Library/Application Support/Surebet/InspectorPreview"
```

Iba tento režim otvorí používateľský náhľad priamo na `/` a oznámi `preview_tracker: true`, `bettracker_v2: true` a `helper_proxy: true` cez `/api/app/meta`. Vyžaduje loopback a vlastný adresár (voliteľne `--helper-url`, predvolene `http://127.0.0.1:18791`). Nepoužíva import, ukážkové dáta ani produkčné účty. Uložte voľné zostatky v BetTracker → Zostatky. Pri podporovanej aktuálnej ponuke môžete upraviť vklady, prepojiť ich alebo vybrať zaokrúhlenie. Pred zápisom server znovu prečíta publikovanú snímku a overí ponuku a zostatky. Samostatná kalkulačka pre 2–4 výbery nič nezapisuje.

Lokálne PUT/POST pre zostatky, rezervácie, ručné vyhodnotenie a zrušenie zostávajú v `tracker-preview.sqlite3` v zadanom adresári. R16–R20 proxy cesty (`/api/arb`, `/api/execution-policy/presets`, `/api/analytics/scorecard`, `/api/arb-analytics`, `/api/prefill/*`, `/api/arb/prep/*`, `/api/bettracker/v2/*`, `/api/helper/*`) sú dostupné výhradne v režime `--preview-tracker` (nikdy v čistom `--upstream` ani `--production`). Štatistiky a kalendár používajú začiatok zápasu, nie čas zápisu. Na mobile ťuknite na označený deň pre jeho výsledok. Na vypnutie stačí zastaviť iba proces náhľadu. Adresár so záznamami zachovajte.

Ak nie sú aktuálne ponuky alebo ich nemožno overiť, stránka tieto stavy rozlíši a samostatne zobrazí ukončené predzápasové záznamy z posledných 20 epizód. Historický výnos je orientačný. História nie je aktuálna ponuka a nemá odkazy na podanie stávky.

Pri aktuálnej ponuke načíta detail pre každú stávkovku iba odkaz na zápas cez `GET /api/arb/leg?bookmaker=…&source=…&fixture=…`. Povolené sú len `prematch` a `prematch-cdp`. Náhľad vráti len `event_url`, overí doménu stávkovky a pri chýbajúcom alebo neplatnom odkaze neponúkne preklik. Odkaz otvorí novú kartu, nevyplní tiket. Po vypršaní ponuky zmizne aj odkaz.

### Rozhranie lokálneho servera

Pri `413 snapshot_too_large` zúžte výber skupín, napríklad na jediný šport. Zníženie `limit` mení len počet riadkov na stránku: server ešte pred stránkovaním zostavuje celú filtrovanú snímku. Hranica 16 MiB sa týka účtovanej veľkosti uložených kariet, nie celkovej pamäte procesu pri dekódovaní a triedení.

`GET /api/app/meta` → `mode: upstream`. Žiadne SSE, odbery ani automatická revalidácia. Čítať iba viditeľnú obrazovku: aktuálny sken najviac raz za 10 s, prevádzkové metriky najviac raz za 30 s. 403 = cesta/metóda nepodporovaná; 502 = nedostupná/nadlimitná/neplatná upstream odpoveď. Nezamieňať za prázdny zoznam. Nikdy nedopĺňať mock; neaktívne ovládanie označiť ako nepodporované.

| Presný GET | Natívny výsledok a význam |
|---|---|
| `/api/arb/history?limit=20` | Prvá strana pôvodného skupinového archívu. `active` znamená otvorenú epizódu, nie aktuálnu príležitosť. `enabled=false` neznamená nulový počet nálezov. |
| `/browse`, `/recent`, `/group`, `/episode` pod `/api/arb/history/` | `/browse` filtruje celý archív; `/recent` obsahuje ukončené epizódy. Pre stabilné poradie epizód začať `/group` s `stable=1`; na ďalšiu stranu poslať rovnaký `group_key` a vrátený kurzor `gep`. Limit strany: 100 pre browse/group, 1 000 pre recent/episode. Pri `410` začať od prvej strany, pri `413` zúžiť filter. `503 archive_unavailable` znamená dočasne nedostupný archív, nie prázdny výsledok ani neplatný kurzor. [Parametre a hranice snímky](odds-inspector.md#ako-sledovať-zaniknutú-arbitráž). |
| `/api/books` | `now,books[],configured,ingest`. `books[].bookmaker,state,usable,sources[]`; `sources[].available,usable,reasons,age,epoch,seq`. Identita presne `FortunaSK,NikeSK,Tipos,Synottip,Stake,TipsportSK,MonacoBetSK`. Stav knihy `ok,partial,degraded,unreachable,waiting` sa líši od administratívneho STOP. |
| `/api/tree?bk=NikeSK` | `#/admin/katalog` načíta evidované zápasy jednej kancelárie aj bez zmeny kurzu. Pri otvorení, zmene kancelárie alebo ručnom obnovení žiada celý strom `now,version,events[]` bez parametra `version` a bez cache. Prázdne `events: []` je platný výsledok. Chýbajúce `src` alebo `id` v ktoromkoľvek riadku znamená chybu odpovede, nie prázdny zoznam. |
| `/api/feed?bk=NikeSK&limit=100` | Stránka zmien jednej zo šiestich kancelárií. Povinné `bk` a `limit` (1–200); voliteľné `before`, `src`, `sp`, `fid`, `kinds`, `live` (`0` alebo `1`). Duplicitný alebo neznámy parameter sa odmietne. Stránky sa neukladajú do cache; pri zmene epochy nepokračovať starým kurzorom. Nejde o SSE odber. |
| `/api/event?bk&src&fid`, `/api/resolution?bk&fid`, `/api/diag?bk` | Detail sa načíta po výbere zápasu v katalógu alebo v kanáli zmien. Náhľad prepustí iba vybrané diagnostické polia. Pri `/api/event` musí odpoveď patriť požadovanej trojici stávkovka, zdroj, ID zápasu. `404 unknown_event` znamená, že zápas nie je dostupný; nesúlad identity v úspešnej odpovedi sa odmietne ako `502`. Surový `/api/raw` sa nesprístupňuje. |
| `/api/review/queue` | Diagnostika zobrazuje `proposals` zo spoločného Inspectora. Prázdne pole znamená prázdny zoznam; chýbajúce alebo neplatné pole znamená nedostupnosť. Ukážkový `/api/app/review` používa odlišnú schému `items`. Náhľad nepovoľuje import ani schvaľovanie návrhov. |
| `/api/ops` | `now,bookmaker_states,modes,quality,collectors,ingestion,rates`. V `bookmaker_states` sú `enabled,state,access_state`; režim je zvlášť. `quality.at` je čas vzorky; počty retained alebo proces active nie sú dôkazom čerstvej ponuky. |
| `/api/odds?bk=FortunaSK&limit=50` | Rovnaká cesta pre ostatné uvedené identity. `now,bookmaker,total,events[]` s ID a počtami trhov, nie s jednotlivými cenami. |
| `/api/quality/history?minutes=15` | Hodnoty 15/60/360/1440. `started_at,points[],sample_sec,step_sec,samples,expected`; zobrazovať skutočný krok a medzery. |
| `/api/bandwidth?range=6h` | 1h/6h/24h/7d/30d. `range,now,start,step,books,sources,series,cost`; rozlišovať bajty prenesené a dekódované. |
| `/api/host`, `/api/servers` | `configured,host,error`; služby sú vo vnútri `host.units`. Servery: `now,servers[],ingest`. Chýbajúci údaj neprevádzať na nulu. |

Časy `now`, `*_at`, `*_seen` sú unixové sekundy, vek je v sekundách. Čas prijatia/cache **neobnovuje potvrdenie** ceny. Pri chybe ponechať čas posledného úspechu, označiť údaj ako neaktuálny. Neinterpretovať čas dávky ako potvrdenie konkrétneho výberu.

Inspector `GET /api/arb` spúšťa `ArbSearch.state()` s revalidáciou a zápisom histórie: v čistom `--upstream` a `--production` režime zostáva zakázaný. Scanner nemá samostatné čítacie web API pre aktuálnu verifikovanú príležitosť. Gateway `GET /odds/v1/sources` a `/odds/v1/changes` poskytujú surové pozorovania (podľa nastavenia `X-Odds-Token`), nie verdikt publikácie. Nenahrádzať Scanner vlastným výpočtom. Bránu ani jej token neprepájať s prehliadačom. Smerom na upstream bez POST/PUT, `boost`, `refresh`, reálnych stávok, účtov, Review zápisov, konfigurácie či prevádzkových príkazov mimo explicitného `--preview-tracker`.

## Aktuálny publikovaný výsledok Scannera (lokálny kontrakt)

`GET /api/app/current` nie je produkčné API Inspectora. Číta výhradne posledný PREMATCH `state.json` bežiaceho Scannera. Pole `surebets` vzniká až po poslednej publikačnej kontrole (`352fcb0`, `surebet/main.py:3436–3438,3472–3495`). Nie je dôkazom odoslania správy ani opätovného overenia v okamihu otvorenia náhľadu. Nikdy nepoužíva `provisional`, `live_state.json`, históriu ani čas zmeny súboru ako náhradu.

Výsledok: `source=scanner.prematch`, `as_of` je `state.updated` (Unix s), `state=available|empty|unavailable`, `reason`, `expires_at`, `opportunities[]`. Len platná snímka so stavom `empty` a prázdnym poľom znamená nulový nález. Neisté, nečitateľné alebo príliš staré dáta patria do `unavailable`. Klient skryje kartu pri najskoršom termíne snímky, príležitosti, nohy, platnosti identity alebo začiatku zápasu aj medzi čítaniami. Keď vyprší posledná karta z neprázdnej snímky, ponuka je nedostupná, nie prázdna. `profit` je ROI v percentách; `legs[].updated` patrí k danej nohe. `first_seen` nie je čas potvrdenia ceny. Výstup Scannera sám nevystavuje `publication_verified` ani `sent_at`.

## Podmienky vedľajšieho nasadenia

Samotný `--upstream` je režim na čítanie. `--preview-tracker` k nemu pridáva používateľský náhľad s lokálnou evidenciou a povolenými R16–R20 proxy trasami. `--scanner-state-path` bez `--production` je samostatný osobný tracker. Integrovaný režim sa zapína iba voľbou `--production` a vyžaduje súčasne `--upstream`, `--scanner-state-path`, `--data-dir`, loopback `127.0.0.1` a bez `--no-seed`:

```
python -m surebet.inspector.redesign --production --port 18796 \
  --upstream http://127.0.0.1:18790 \
  --scanner-state-path /cesta/k/lokalnomu/state.json \
  --data-dir /cesta/k/osobnemu-ledgeru
```

V produkčnom režime `GET /api/app/meta` vracia `mode: "production"` a `production: true`. Archív a administrácia sa čítajú výhradne cez existujúci allowlist pôvodného Inspectora (iba GET; `/api/arb` zostáva zakázaný, lebo na starom backendom revaliduje a zapisuje históriu). Aktuálne príležitosti a dôkaz pri rezervácii sa čítajú výhradne z explicitného lokálneho `--scanner-state-path` (bounded, `O_NOFOLLOW`, allowlist projekcia; nikdy zo `snapshot_reader.read_current()`, nikdy z upstream `/api/arb`, nikdy z mocku). Zápisy sú povolené len na osobné ledger cesty (`/api/app/bets*`, `/api/app/balances/*`) do lokálneho SQLite súboru v `--data-dir`; všetky ostatné mutácie vrátane `/__preview/scenario` vracajú `403 read_only`, a nič sa nepreposiela na pôvodný Inspector. `--data-dir` nesmie byť vnútri balíka redesignu, Scanner súbor nesmie byť vnútri `--data-dir` a voliteľný `--legacy-path` (jednorazový import `tracker.json`) musí byť vnútri `--data-dir`. Pôvodný osobný CLI (`--scanner-state-path` bez `--production`) a upstream-only preview (`--upstream` bez `--production`) ostávajú nezmenené.

Operátorské zápisy cez náhľad nepreposielajte. Voliteľná [stránka `/operator` pôvodného Inspectora](odds-inspector.md#ovládanie-hľadania-na-pôvodnom-inspectore) používa jeho existujúce API. Potvrdenie incidentu neobnovuje zber.

Archív má aj serverovú závislosť: produkčný pin Inspectora `cf8aed4e` nemá trasu `/api/arb/history/browse`; integrovaný `1cac17b` ju obsluhuje v `surebet/inspector/server.py`. Samotné nasadenie statických súborov alebo zmena allowlistu náhľadu teda nepridá stránkovanie na starý backend. Neznáma trasa nie je prázdny archív. Kým nie je schválené nasadenie kompatibilného Inspectora, úplný tok overovať iba nad izolovaným backendom.

Pri príprave balíka Inspectora nevyberajte súbory len podľa adresára `surebet/inspector/`. Lokálne načítanie `surebet.inspector.__main__` z revízie `85199a4` zahŕňalo aj zmenené `surebet/review_queue.py` a `surebet/bookmakers/tipos/mapping.py`. Je to dôkaz závislosti, nie pokyn aktualizovať kolektor Tipos: testujte presný balík v oddelenom procese s dočasnými databázami, vrátane pluginov a statických súborov načítavaných až pri HTTP požiadavke.

Pre prvú rezerváciu nestačí zobrazovaný názov trhu: producent musí do publikovaného riadka zapísať `canonical_market`. Produkčná revízia `352fcb0` toto pole neobsahuje; lokálny kandidát Scannera `16c29d1` ho pridáva na tej istej báze. Nenasadzovať namiesto neho celú vetvu Inspectora. Bez poľa osobný tracker rezerváciu odmietne; história nie je náhradný zdroj.

Návrat po teste: zastaviť iba vedľajší proces. Ak boli vykonané osobné zápisy, zachovať SQLite ledger; pôvodný JSON po nových transakciách nie je bezstratová záloha. Samotné zobrazenie archívu nie je dôvod na migráciu žiadnej databázy.