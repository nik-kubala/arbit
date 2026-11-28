# Zjednotený dashboard kurzov (viac serverov)

Rozšírenie inšpektora (`python -m surebet.inspector`, pozri `docs/odds-inspector.md`): jeden dashboard prijíma
kurzy od ľubovoľného počtu scraper serverov (protokol `surebet-ingest/1`), zobrazí ich oddelene po serveroch
aj zjednotene po stávkovkách a nad zjednoteným, overeným pohľadom hľadá arbitráže. Produkčný scanner sa
nemení: publisher je samostatný proces, ktorý číta lokálny export `/odds/v1` scraper servera.

```mermaid
flowchart LR
  subgraph S1[server srvA]
    A1[scanner INGEST_SERVE=1 / ingestion serve] -- "/odds/v1 (127.0.0.1:8770)" --> P1[publisher]
  end
  subgraph S2[server srvB]
    A2[zberač] -- /odds/v1 --> P2[publisher]
  end
  P1 -- "POST /ingest/v1/batches (Bearer, TLS alebo SSH tunel)" --> I[ingest :8791]
  P2 --> I
  I --> F[Fleet: autentifikácia, inštancie, dostupnosť producenta]
  F --> H[Hub: prúd srvA/main/pre … v dráhe stávkovky]
  H --> R[resolve: zjednotenie po trhoch]
  R --> UI[UI :8790 Servery / Stávkovky / Kurzy / Arbitráž]
  R --> ARB[ArbSearch: find_surebets, rodiny zo scoped resolvera]
```

## Spustenie

### Dashboard (napr. na notebooku)

```bash
source venv/bin/activate
python -m surebet.inspector producers add srvA --bookmakers fortuna,tipsport_sk   # vypíše token JEDENKRÁT
python -m surebet.inspector producers add srvB --bookmakers fortuna --priority 1
python -m surebet.inspector --only-export                                       # UI http://127.0.0.1:8790, ingest 127.0.0.1:8791
```

- Producenti sú v `dashboard_producers.json` (v `.gitignore`, práva 0600, ukladá sa iba SHA-256 tokenu).
  Príkazy: `producers add|rotate|update|remove|list|family`; zmeny sa načítajú za behu (bez reštartu).
  `--bookmakers '*'` povolí všetky stávkovky. Odobratie/rotácia okamžite zneplatní starý token.
- Voľby: `--ingest-host` (127.0.0.1), `--ingest-port` (8791), `--no-ingest`, `--producers PATH`,
  `--tls-cert/--tls-key` (povinné pre inú adresu ako loopback), `--max-body-mb` (64, po rozbalení gzip),
  `--max-books` (64 aktívnych stávkoviek), `--max-streams` (64 prúdov na inštanciu producenta, PREMATCH + LIVE
  = 2 na stávkovku), `--family BK=RODINA` (opakovateľné, pozri Rodiny). Bez `--only-export` číta dashboard aj lokálne exporty
  z `BOOKMAKERS`/`INGEST_REMOTE` ako doteraz.
- UI ostáva iba na localhoste. Vzdialený prístup k UI: `ssh -L 8790:127.0.0.1:8790 dashboard-host`.
- Prevádzka servera (`docs/remote-server-deployment.md`): `--export-timeout S` (čítanie exportu, predvolene 5 s;
  pomalá brána/Tipos 30 s), `--ops MENO=URL` (opakovateľné; JSON stav procesu, napr. CDP brána
  `http://127.0.0.1:8780/api/status` so schémou `surebet-collector-status/1`, iné JSONy sa zobrazia genericky),
  `--ops-file MENO=SÚBOR` (opakovateľné; lokálny JSON stav producenta, napr. `ingest_status.json` natívnej
  Fortuny/Tiposu; čítanie má pevný strop a do API ide len sanitizovaný adaptívny snapshot, nie surové telo),
  `--host-status SÚBOR` (výstup `python -m surebet.server.monitor`, schéma `surebet-host-status/1`: CPU/RAM
  jednotiek, disk, upozornenia). API `GET /api/ops` (zberače, stav stránok, `modes` po stávkovke a zdroji/režime,
  `conflicts`, host, `rates`) a `GET /api/host`; v UI záložka **Prevádzka**. `ingesting` je pravda len pri použiteľnom
  zdroji s aspoň jedným práve platným kurzom (otvorený trh, ktorý nie je po `max_age` a ponúka aspoň jeden
  výsledok) – bežiaca služba, heartbeat ani prijaté zápasy nie sú dôkazom kurzov. `last_batch` je čas
  poslednej dávky práve toho zdroja (nie celej stávkovky).
- `rates` = tempo zberu po (stávkovka, producent, `source`): adaptívne hlásenie zberača (`collector_state.adaptive_rate`),
  natívne `adaptive_rate` v HTTP štatistikách stavu producenta z `--ops`/`--ops-file` a pasívni zberatelia bez
  regulátora (`transport="passive"`). `source` = nakonfigurovaný `--ops`/`--ops-file` názov, takže tá istá stránka
  na dvoch endpointoch nie je jeden záznam. Pasívny režim nemá učenie tempa, preto sú adaptívne polia `null` (N/A),
  nie nuly; `age`/`stale` sa prepočítavajú pri každom čítaní API (hlásenie staršie než 120 s je stale) a `freshness`
  dáva pevne ohraničenú distribúciu veku hlásení (nie kurzov). Čas pozorovania je čas v stave, pri `--ops-file`
  inak čas zápisu súboru (súbor sa polluje vlastným vláknom, nezávisle od časového limitu HTTP statusov); do metrík
  sa nekopírujú surové telá, `path` obsahuje len známe pruhy (nikdy ľubovoľné kľúče stavu), dôvody zmien tempa sú
  len známe kódy regulátora a prekročenie stropu nálezov producenta sa hlási v `truncated`. Pomocný kanál (Chance)
  je `auxiliary` s `parent` – nie samostatná stávkovka.
- `conflicts`: `duplicate_producer` = ten istý zdroj (stávkovka, source) na dvoch exportoch (číta sa prvý;
  taký zdroj je pre dashboard nepoužiteľný – jeho zápasy vypadnú z arbitráže, kým duplicita nezmizne),
  `multiple_producers` = dva rôzne producenti tej istej stávkovky a režimu (prematch/LIVE); producent je
  export pri pull zdrojoch a `server/instance` pri push prúdoch (dve vetvy jednej inštancie nie sú konflikt),
  zoznam je v `producers`.

### Scraper server

```bash
# 1) export lokálneho zberu (scanner beží ako doteraz, len s exportom na loopback)
INGEST_SERVE=1 python -m surebet.main          # alebo: python -m surebet.ingestion serve
# 2) publisher v druhom procese (systemd jednotka podľa potreby)
PUBLISH_TOKEN=<token> python -m surebet.ingestion publish \
    --dashboard http://127.0.0.1:8791 --instance main [--bookmakers fortuna] [--ca-file cert.pem]
```

- Spojenie so vzdialeným dashboardom: SSH tunel zo servera
  `ssh -N -R 8791:127.0.0.1:8791 notebook` alebo `ssh -N -L 8791:127.0.0.1:8791 dashboard-host`,
  publisher potom posiela na `http://127.0.0.1:8791`. Alternatíva: dashboard s `--ingest-host 0.0.0.0
  --tls-cert --tls-key` a publisher `--dashboard https://… --ca-file`. Publisher odmietne `http://` na
  inú adresu než loopback (token by šiel nešifrovane).
- `.env`: `PUBLISH_URL`, `PUBLISH_TOKEN` (tajné, aj v paneli medzi SECRETS), `PUBLISH_INSTANCE` (`main`),
  `PUBLISH_CA_FILE`, `PUBLISH_INTERVAL` (0.2 s). Token sa nikdy nezadáva ako argument príkazového riadku.
- Viac procesov na jednom serveri: rôzne `--instance`. Dve inštancie s rovnakým menom a iným behom naraz
  dashboard odmietne (`409 instance_conflict`) – kým sa stará neodhlási (`bye`) alebo 15 s neozve.

### Lokálna ukážka a overenie

```bash
python tools/dashboard_fleet.py --port 18790          # 2 servery, DemoBetA/B, http://127.0.0.1:18790
python tools/dashboard_fleet.py --check [--tls]       # E2E: zjednotenie, arbitráž, výpadok, reštarty
python tools/dashboard_load.py --fixtures 2000        # výkon (všetko v jednom procese na loopbacku)
```

## Protokol `surebet-ingest/1`

`POST /ingest/v1/batches`, `Authorization: Bearer <token>`, `Content-Type: application/json`, voliteľne
`Content-Encoding: gzip` (publisher od 16 KiB). Obálka:

| pole | význam |
|---|---|
| `protocol` | `"surebet-ingest/1"` |
| `server` | voliteľné; ak je, musí sa rovnať menu producenta z tokenu (inak 403) |
| `instance` | `^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$` – proces na serveri |
| `run` | `^[A-Za-z0-9_-]{1,32}$` – nový pri každom štarte publishera |
| `sent_at`, `agent` (≤120), `families` (≤64, len informatívne), `problems` (≤10 × 300 znakov), `bye` | |
| `batches` | ≤512 dávok presne vo formáte `/odds/v1/changes` (kontrakt `surebet/ingestion/contract.py`) |

Odpoveď 200: `{protocol, server, instance, run, server_time, results[], cursors[]}`;
`results[i] = {bookmaker, source, seq, status: applied|duplicate|gap|rejected, detail, resync, permanent}`,
`cursors = [{bookmaker, source, epoch, seq, resync}]` pre všetky prúdy inštancie (`epoch/seq = null` = pošli
snapshot). Chyby: 400 `invalid_json`/`invalid_envelope`/`unsupported_protocol`, 401, 403, 404, 409
`instance_conflict` (+`Retry-After`), 411, 413 `too_large`, 415, 503 `busy` (+`Retry-After: 1`).
`GET /ingest/v1/hello` overí token a vráti limity.

### Sekvencie a pripojenie sú oddelené (oprava 2)

- `epoch/seq/after` dávky sú **natívne** z exportu zberača; publisher ich nemení a dashboard nevkladá žiadne
  syntetické dávky. Prázdna delta (`after == seq`) je natívny heartbeat exportu a obnoví platnosť (ttl).
- Kurzory dashboardu sú pravda: po každej odpovedi ich publisher prevezme. Neznámy výsledok doručenia
  (timeout, stratená odpoveď) → publisher pošle prázdnu synchronizačnú obálku, prevezme kurzory a pokračuje
  bez duplicít; stratená dávka → `gap` → `resync` → snapshot. Reštart exportu = nová epocha = snapshot.
  Reštart dashboardu = prázdny store = `gap` → snapshot. Nový beh publishera pokračuje od kurzora dashboardu.
- Dostupnosť producenta je samostatná vrstva (Fleet) nad prúdom, store sa nemení:
  `producer_bye`, `producer_silent` (>15 s bez obálky), `previous_run` (prúd ešte z behu pred reštartom, kým
  nový beh nepotvrdí dávku), `producer_removed`, `bookmaker_not_allowed`. Dáta ostávajú viditeľné, ale nie sú
  „available“ a do zjednotenia ani arbitráže nevstupujú. Prúd bez obálky dlhšie než 1 h sa zabudne.
- Stavy servera v UI: `online`, `degraded` (problémy alebo nepoužiteľný prúd), `stale` (>15 s), `offline`
  (>120 s, `bye`, alebo obnovené po reštarte dashboardu), `error`, `waiting` (registrovaný, ešte sa neozval).
- Prázdny heartbeat nečaká na spätný tlak zápisu histórie (záplava jedného producenta nesmie spôsobiť
  falošné zastaranie iného); dávka s obsahom čaká najviac 10 s, menej než timeout publishera (30 s).

## Identity (oprava 5)

| identita | rozsah |
|---|---|
| server | meno producenta v `dashboard_producers.json` (autentifikované tokenom) |
| inštancia | `server/instance`; beh `run` odlišuje reštarty |
| prúd | `server/instance/natívny_zdroj` v dráhe stávkovky (pull exporty majú natívne meno ako doteraz) |
| stávkovka | kľúč `BOOKMAKER_RE`, povolený producentovi |
| zápas | id stávkovky (`fixture.id`) v rámci stávkovky – rovnaké id v dvoch prúdoch sa zjednotí len pri zhode športu a domácich/hostí |
| trh / výsledok | id trhu / výsledku stávkovky v rámci zápasu |
| aktualizácia | `(prúd, epoch, seq)` |

Rôzne id zápasu sa **nikdy** nezlučujú ani sa netvrdí, že ide o rôzne udalosti. Rovnaké id s nezhodnou
identitou → `identity_conflict`, zápas je vylúčený z arbitráže a v UI zostanú oba prúdy.

## Zjednotenie kurzov (oprava 1)

Pre každý zápas (`surebet/inspector/resolve.py`) sa berú len **dostupné** prúdy (použiteľné podľa store a bez
výhrady Fleetu). Pravidlá sú deterministické:

1. LIVE má prednosť: ak je zápas LIVE v ktoromkoľvek prúde, prematch kópie sa ignorujú (`live_elsewhere`,
   ak LIVE prúd nie je dostupný).
2. Hlavička zápasu: najnovšie `confirmed_at`, potom vyššia priorita producenta, potom menšie id prúdu.
3. Trhy: zjednotenie podľa id trhu cez všetky dostupné prúdy. Pri viacerých kópiách vyhráva najnovšia
   (`market.confirmed_at`, inak zápasu), potom priorita, potom id prúdu – **čerstvosť má prednosť pred
   prioritou** (starší kurz nesmie prebiť novší stav, napr. pozastavenie). Trh sa berie celý z jedného prúdu,
   výsledky sa nemiešajú.
4. Vylúčenie: rozdielna sémantika (`semantics_conflict`), rovnaké id výsledku s inou rolou
   (`selection_conflict`), alebo dôkaz stiahnutia – iný prúd trh mal a novšie ho odstránil
   (`withdrawn_in_newer`, podľa trackera). Chýbajúci trh v inom prúde nedokazuje nič, ani pri `complete=True`
   (úplnosť platí len pre rozsah toho producenta).
5. Trhy z iného než hlavičkového prúdu nesú vlastné `confirmed_at/max_age` a platnosť obmedzenú termínom
   svojho prúdu. `trace` kurzu obsahuje skutočný zdrojový prúd.

Surové dáta každého prúdu zostávajú v store a sú inšpektovateľné v pracovnej ploche stávkovky
(`#/b/BK/srvA/main/pre/fid`). `/api/resolution` ukazuje nosiče, víťaza každého trhu a vylúčené trhy s dôvodom.
Kurzy z dvoch prúdov tej istej stávkovky majú v arbitráži rovnaké `bookmaker` → nikdy nie sú nezávislé knihy.

## Rodiny stávkoviek (oprava 3)

`Hub.family(bk)` zbiera tvrdenia z autoritatívnych zdrojov: `arbitrage.BOOK_FAMILY` (register + Tipsport),
`--family` dashboardu a `families` v súbore producentov (`producers family BK RODINA`). Jedna zhodná hodnota =
overená rodina. Rozpor → `family_conflict`, žiadne tvrdenie → `family_unknown`: stávkovka je z arbitráže
vylúčená (fail closed). Rodina deklarovaná producentom v obálke sa iba zobrazí (nezhoda = upozornenie).
Globálna `BOOK_FAMILY` sa nemení; `find_surebets(..., family=...)` dostane mapu len pre dashboard,
scanner používa predvolenú `book_family`. Demo stávkovky: `--family DemoBetA=DemoBetA --family DemoBetB=DemoBetB`.

## Pokrytie vs. úplnosť (oprava 4)

- **Prijaté pokrytie** (`coverage` v `/api/books`): počty zápasov, trhov, LIVE/prematch, zápasy z viacerých
  prúdov, vylúčené trhy – iba čo dashboard reálne prijal.
- **Úplnosť ponuky** po prúde (`offering`): `unknown` (bez deklarácie), `incomplete` (pending/gaps),
  `unverified`, `matches_declared` – len v rozsahu objavovania toho prúdu. Na úrovni stávkovky je vždy
  `not_verified`: dashboard nemá nezávislý dôkaz úplnej ponuky stávkovky.

## Bezpečnosť

- Ingest: Bearer token (SHA-256 v súbore, `hmac.compare_digest`), povolené stávkovky na producenta, limity
  tela (64 MiB po rozbalení, `--max-body-mb`, gzip bomba → 413; snímka 2000 zápasov × 80 trhov ≈ 75 MB JSON
  potrebuje vyšší limit), max. 64 súbežných spojení (503), timeout 30 s, max. 64 prúdov na inštanciu,
  64 aktívnych dráh (zabudnutý prúd miesto uvoľní, história ostáva čitateľná), 256 inštancií. Iná adresa
  než loopback iba s TLS.
- UI: kontrola `Host`, POST iba s rovnakým `Origin`, iba localhost.
- Dashboard nerobí žiadne požiadavky na stávkovky ani PulseScore.

## Merania

`tools/dashboard_load.py` (MacBook, arm64; 2 servery, srvB = polovica trhov srvA + rovnaký počet vlastných):

| scenár | Python | výsledok |
|---|---|---|
| snapshot 2000 zápasov × 20 trhov (21 MB JSON) | 3.11 | 0,92 s (≈2 170 zápasov/s) |
| delta 10 % zápasov (4,3 MB) | 3.11 | medián 195 ms, max 207 ms |
| heartbeat srvB počas záplavy srvA | 3.11 | max 1,5 ms |
| zjednotenie 2000 zápasov (cache) | 3.11 | medián 2,7 ms |
| export pre arbitráž 2000 zápasov / 46 000 kurzov | 3.11 | prvý 507 ms, potom medián 51 ms |
| `/api/books`, `/api/odds` (500), `/api/resolution` | 3.11 | 3,9 / 4,2 / 2,4 ms |
| snapshot 5000 × 20 (53 MB JSON) | 3.14 | 2,6 s (≈1 900 zápasov/s) |
| delta 10 % z 5000 (10,9 MB), 10 kôl za sebou | 3.14 | medián 573 ms, max 10,7 s (spätný tlak histórie, strop 10 s) |
| heartbeat srvB počas záplavy srvA | 3.14 | max 48 ms |
| zjednotenie / export 115 000 kurzov / `/api/books` | 3.14 | 18 / 177 / 27 ms (medián) |

E2E `tools/dashboard_fleet.py --check` (reálne procesy dashboardu a publisherov): server online 0,26–0,51 s,
detekcia výpadku (kill -9) 14,3–14,8 s (STALE_SEC 15), obnova po reštarte servera 0,26–0,53 s, po reštarte
dashboardu 0,8–1,0 s; HTTP na 3.11 aj TLS na 3.14.

## Obmedzenia

- Snapshot je jedna dávka a nedá sa deliť: väčší než `--max-body-mb` → publisher stlmí len tento prúd na 60 s
  a hlási problém; treba zvýšiť limit dashboardu.
- Pri trvalých záplavách delt (desiatky tisíc zmien/s) je úzkym hrdlom zápis histórie (SQLite); spätný tlak
  spomalí príjem dávok s obsahom danej stávkovky.
- Rovnaký zápas pod rôznymi id (napr. iný feed tej istej stávkovky) sa nezlučuje; zobrazí sa dvakrát.
- `withdrawn_in_newer` používa čas príjmu dashboardom (konzervatívne: môže vylúčiť o chvíľu dlhšie).
- `servers.json` slúži len na zobrazenie po reštarte dashboardu; dostupnosť sa vždy odvíja od nových obálok.
