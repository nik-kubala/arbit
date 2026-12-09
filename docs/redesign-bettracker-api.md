# BetTracker: HTTP kontrakt pre ARCH a Opus

BetTracker eviduje ručne prijaté stávky. Neodosiela stávky, nevolá stávkovky a nevyhodnocuje výsledky automaticky.

## Režimy

- **Osobný (`meta.mode = "tracker"`)**: loopback server použije `AppState(data_dir, None, seed=False, scanner_state_path=path, legacy_path=...)`. `path` je dôveryhodná lokálna cesta k PRE-MATCH Scanner `state.json` z konfigurácie operátora, nikdy z HTTP tela. Každý prvý zápis číta nanovo jediný bežný súbor (limit 16 MiB, bez symlinkov, cache, SSH a HTTP) a premietne iba finálne `surebets`. Chýbajúci či neplatný súbor neumožní prvý zápis. Dáta `tracker.sqlite3` ulož do perzistentného súkromného adresára. Starý `tracker.json` sa migruje iba pri explicitnom `legacy_path`; nezmení sa.
- **Demo (`meta.mode = "mock"`)**: syntetické príležitosti a samostatná `tracker-demo.sqlite3`; simulačný `allow_overdraw` sa mimo dema neuplatní.
- **`--upstream` (`meta.mode = "upstream"`)**: existujúci read-only náhľad. Nevytvorí ledger ani review súbor, BetTracker trasy a POST/PUT vrátia `403 read_only`. Zachovať existujúci allowlist a read-only `GET /api/app/current`; nikdy neproxyovať `GET /api/arb`.

Osobný režim CLI: `python -m surebet.inspector.redesign --scanner-state-path /cesta/ku/state.json --data-dir /sukromny/adresar`. Nepoužíva `--upstream`, nevytvára demo tikety a neimportuje JSON automaticky. Bez výslovného adresára sa nespustí.

Osobný `GET /api/app/current` a zápis zdieľajú Scanner-final validáciu. Pri prvom zápise musí kľúč označovať presne jeden riadok aj pred vyradením expirovaných kandidátov a musí súhlasiť pôvodný, nezaokrúhlený `first_seen`. `canonical_market` pochádza zo Scanneru, nie z titulku ani z odvodenia z kľúča. Server si sám overí termíny platnosti, verifikáciu zhody/vyhodnotenia, natívne výbery a presný kurz. Prijaté vklady prepočíta existujúcim enginom. UI nikdy nepoužíva archivovaný riadok ako dôkaz prvého zápisu.

## Trasy

| Trasa | Vstup a úspešná odpoveď |
|---|---|
| `GET /api/app/balances` | `{balances, log}`; stávkovka má `balance_eur`, `reserved_eur`, `available_eur`, `updated_at`. `log` je audit vrátane zmien rezervácie, sumy a zostatku po zmene. |
| `PUT /api/app/balances/<book>` | `{available_eur, note?}` → `{balances, log}`. Operátor nastavuje **dostupnú**, nie celkovú sumu; rezervácie zostávajú zachované. |
| `POST /api/app/bets` | `{client_request_id, stakes_eur, opportunity, calc?}` → `201 {bet, balances, duplicate:false}`. `balances` je priamo mapa podľa kľúča stávkovky. |
| `GET /api/app/bets` | `{bets, total}`; `total` pred stránkovaním. Najnovší záznam prvý. |
| `GET /api/app/bets/stats` | `{timezone, as_of, total, last_30_days, daily, weekly, monthly}`. |
| `POST /api/app/bets/<id>/settle` | `{confirmed:true, legs:["lost", {"result":"won", "actual_payout_eur":21.68}]}` → `{bet, balances}`. Výsledky sú v poradí uložených nôh. |
| `POST /api/app/bets/<id>/cancel` | `{reason?}` → `{bet, balances}`. Len uvoľní rezerváciu; nie je to refund ani vyhodnotený tiket. |

Mutácie vyžadujú JSON objekt a rovnaký `Origin`/`Host`. Pri `POST /api/app/bets` je `opportunity` objekt `{key, episode, market, start, legs, raw}`. `episode` je pôvodný `first_seen`; `market` zobrazený názov; `start` pôvodný čas zápasu; `legs` obsahujú `bookmaker`, `outcome`, `price` v poradí vkladov; `raw` je zobrazený Scanner riadok vrátane plných natívnych `source`, `fixture`, `market_id`, `selection_id`, `trace`, `price` na každej nohe. Tieto polia sú očakávania používateľa, nie dôkaz. `calc` je voliteľná kontrola UI výpočtu.

**Retry:** po neistej HTTP odpovedi pošli úplne rovnaké telo s rovnakým `client_request_id`; `200 duplicate:true` nečíta Scanner ani znova nerezervuje. Zmena tela pod už uloženým ID je `409 idempotency_conflict`. Nový úmysel = nové ID. Iný natívny výber alebo kurz = `409 opportunity_changed`; chýbajúci/expirujúci dôkaz = `422 not_actionable`; nedostatok prostriedkov = `422 insufficient_balance` s `shortfalls[]` (`book`, `needed_eur`, `available_eur`). Aktívny či vyhodnotený záznam tej istej epizódy je `409 already_tracked`.

**Vyhodnotenie:** `won|lost|void`; `refunded` sa normalizuje na `void`. Pri `won` je predvolená uložená výplata enginu; operátor môže výslovne zadať skutočnú hrubú výplatu vrátane vkladu, v presných centoch. Pri `lost` je výplata nulová, pri `void` presne vklad. `actual_payout_eur` zostáva pri čakajúcej nohe `null`. Tiket má výsledok `void` iba ak sú všetky nohy `void`, inak `won|lost|even` podľa čistého výsledku. Opakované rovnaké výsledky a efektívne výplaty nemenia účty; iný settlement už spracovaného tiketu je `409`. Pôvodný kurz, vklad a očakávaná výplata sa nezmenia.

**História:** `status=pending|settled|cancelled`, `result=won|lost|void|refunded|even` (`refunded` = `void`), `book=<slug>`, `sport=<slug>`, `q=<text>`, `from=<epoch>` (vrátane), `to=<epoch>` (bez samotnej hranice), `offset=<n>`, `limit=<1..500>`; časový filter používa `created_at`. Bez `limit` vráti celý výsledok. Chybný filter → `400 invalid_query`.

**Štatistiky:** iba `settled`, podľa `settled_at` v UTC. Položka má `settled_count`, `stake_eur`, `profit_eur`, `roi_pct`; obdobia majú `start_date` (týždeň začína v pondelok). `last_30_days` je posledných 30 × 24 hodín. ROI = 100 × realizovaný zisk / súčet vkladov vyhodnotených tiketov (vrátane void), na 0,01 p. b. (`ROUND_HALF_UP`), pri nulovom obrate `null`.

## Integrácia a testy

`feat/bettracker-ledger-20261209` je jediný zdroj `bettracker_store.py`/migrácie. Z `feat/persistent-bettracker` použiť HTTP dispatch, test a zmeny zapojenia v `server.py`; pri integrácii zachovať upstream transport, bezpečný allowlist a Scanner reader vetvy `design/app-redesign-20261209`. WIP úložisko z HTTP worktree neintegrovať. ARCH nastaví `scanner_state_path` iba na lokálny Scanner súbor; nepoužiť vzdialený `SnapshotReader` ani s `ttl=0`.

Osobné UI načítava `/api/app/current`, nie demo `/api/app/arb`. Posiela pôvodný `first_seen` (nie `active_since`) a pre prípad neistého výsledku drží nemenné telo a ID zápisu. Mutácie patria iba do režimu `tracker`/`mock`; pri `upstream` UI nevolá stávkové zostatky ani zápisy. Pri vyhodnotení zobrazuje uloženú výplatu enginu, nie lokálne zaokrúhlený odhad.

Pri vypnutí modulu zachovaj SQLite súbor. Návrat k pôvodnému JSON writeru po nových SQLite zápisoch nie je bezstratový, hoci migrácia pôvodný JSON nemení.

Po integrácii spusti offline `python -m surebet.inspector.redesign.tests_bettracker_http` a `python -m surebet.inspector.redesign.tests_bettracker`. HTTP test štartuje skutočný loopback server a používa atomicky nahrádzaný testovací Scanner súbor aj dočasnú SQLite databázu.
