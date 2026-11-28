# Fortuna (iFortuna.sk) – presný postup spustenia všetkého naraz

Cieľ: PRE-MATCH aj LIVE súčasne, **všetky športy**, nepretržité obnovovanie a sledovanie
(webový panel). Žiadne prebíjanie po jednom športe – jeden proces scanner + jeden proces panel.

---

## 1. Čo potrebujes vedieť najskôr (prečo ti to predtým „neobnovovalo")

Fortuna má **dva rôzne filtre športov**, ktoré sa ľahko pomýlia:

| Premenná | Čo rozhoduje | Default |
|---|---|---|
| `FORTUNA_LIVE_SPORTS` | **Ktoré športy sa zbierajú** cez WebSocket + REST snímky | prázdne = **všetky** |
| `LIVE_SPORTS` | **Ktoré športy scanner vôbec zobrazí** (filtruje hotové eventy) | `soccer,esports` |

⚠️ **Toto je najčastejšia príčina tvojho problému:** ak si zapla jeden šport (napr. hokej)
v `FORTUNA_LIVE_SPORTS`, ale `LIVE_SPORTS` ostalo na defaulte `soccer,esports`,
dáta sa zbierali, ale **nezobrazili sa**. Alebo naopak – šport mimo priority dostával
odbery a snímky až ako druhé, takže obnova bola menej častá.

Ďalšie dôvody pomalšej obnovy LIVE (všetky sú v kóde zámerne):

- **WS posúva len zmeny** – Fortuna tlačí nový kurz okamžite, ale len keď sa zmenil.
- **REST snímky/dorovnanie** zdieľajú tempo LIVE katalógu: `FORTUNA_LIVE_MIN_INTERVAL` (0,5 s)
  znamená najviac 2 GET/s; `FORTUNA_LIVE_SNAPSHOT_WORKERS=2` kryje súbežnosť, nie 4 GET/s.
- **Dorovnanie** po strate WS správy čaká do `FORTUNA_LIVE_RECONCILE_SEC` (90 s).
- **Ticho na WS dlhšie ako 25 s** (`FORTUNA_LIVE_STALE_SEC`) = kurz sa nepoužije,
  kým príde nová správa alebo snímka. To je poistka proti starým kurzom, chyba to nie je.

---

## 2. Nastavenie `.env` (všetko naraz, všetky športy)

V koreni projektu uprav `.env` takto (sekcia Fortuna + LIVE):

```env
# --- Fortuna cez spoločnú zbernú vrstvu (adaptér) ---
BOOKMAKERS=fortuna

# --- Fortuna PRE-MATCH: všetky športy (prázdny filter = všetko) ---
FORTUNA_SPORTS=
FORTUNA_TOURNAMENTS=
FORTUNA_MODE=balanced
FORTUNA_MIN_INTERVAL=0.25
FORTUNA_WORKERS=2
FORTUNA_OVERVIEW_BATCH=2
FORTUNA_OVERVIEW_REFRESH=1

# --- Fortuna LIVE: zapnuté, všetky športy ---
FORTUNA_LIVE=1
FORTUNA_LIVE_SPORTS=
FORTUNA_LIVE_MIN_INTERVAL=0.5
FORTUNA_LIVE_SNAPSHOT_WORKERS=2
FORTUNA_LIVE_MAX_FIXTURES=500

# --- LIVE surebety: sem daj VŠETKY športy, ktoré chceš vidieť ---
# (toto bol tvoj problém: default je len soccer,esports)
LIVE_ENABLED=1
LIVE_SPORTS=soccer,esports,icehockey,tennis,basketball,table-tennis,volleyball,handball
```

Natívny PREMATCH zahŕňa doložené vetvy zápasov, outrightov a dostihov. Outrighty a dostihy sa
zobrazujú v Inspectore, ale bez sémantiky sa nepoužijú v arbitráži. `FORTUNA_LIVE_MAX_FIXTURES=500`
je konfiguračný strop počtu odberov, nie nameraná kapacita. Pozri
[`VERIFICATION.md`](../surebet/bookmakers/fortuna/VERIFICATION.md) pre pokrytie a výsledky meraní.

Dostupné názvy športov pre `LIVE_SPORTS` (a ich ID Fortuny pre `FORTUNA_LIVE_SPORTS`,
ak by si niekedy predsa len chcel zúžiť zber):

| Názov scannera | ID Fortuny |
|---|---|
| `soccer` | `ufo:sprt:00` |
| `tennis` | `ufo:sprt:0x` |
| `basketball` | `ufo:sprt:0i` |
| `table-tennis` | `ufo:sprt:0j` |
| `icehockey` | `ufo:sprt:0w` |
| `volleyball` | `ufo:sprt:0m` |
| `handball` | `ufo:sprt:0y` |
| `esports` | `ufo:sprt:02` / `03` / `04` |

**Pravidlo:** nechaj `FORTUNA_LIVE_SPORTS=` prázdne (zbiera sa všetko) a filtruj iba cez
`LIVE_SPORTS`. Tak sa nič nestratí a zobraziť si môžeš kedykoľvek ďalší šport bez zásahu do zberu.

### Rýchlejšia obnova LIVE (voliteľné, až po overení)

Default je konzervatívny. Ak chceš častejšie REST snímky, zvýš súbežnosť:

```env
FORTUNA_LIVE_SNAPSHOT_WORKERS=4
```

⚠️ Zvyšovať postupne a sledovať `ingest_status.json` (`adapter.prematch.http.metrics`).
Pri 403 si Fortuna pauzu 15 min a sťahovanie stojí.
Bezpečné maximum odporúča meranie `python -m surebet.fortuna.probe r9` (a WS kapacitu `r10`),
samostatne, nie súbežne s bežiacim scannerom, pozri `surebet/fortuna/README.md`.

---

## 3. Spustenie všetkého naraz (Mac, lokálne)

V aktívnom venv (`source venv/bin/activate`) v koreni projektu:

```bash
# 1) Trvalý scanner: Fortuna PRE-MATCH na pozadí + LIVE vlákno každé ~3 s + prepočet surebetrov
python -m surebet.main

# 2) Webový panel na sledovanie (druhý terminál)
python -m surebet.web
```

Panel: `http://localhost:8090` (heslo sa nastavuje raz cez `python -m surebet.web_setup`).

To je celé – **žiadne ďalšie príkazy**. Scanner sám:

- objavuje všetky športy/turnaje/zápasy PRE-MATCH a nepretržite ich obnovuje
  (interval podľa blízkosti začiatku: ≤1 h → 2 min, ≤6 h → 5 min, ≤24 h → 15 min),
- LIVE zápasy odoberá cez WebSocket `ws-offer.ifortuna.sk` + REST snímky,
- prepočítava surebety každých `INTERVAL_SEC` (60 s) a posiela Telegram upozornenia.

⚠️ **Dôležité obmedzenia:**

- Zmena `.env` vyžaduje **reštart scanneru** (aj panela) – config sa čítal pri štarte.
- Rate limity platia len v jednom procese.
- Panel je samostatný proces, ktorý len číta stavové JSON súbory – nesdíľa pamäť scanneru.

---

## 4. Skratky na overenie (voliteľné)

```bash
# Jeden úplný PRE-MATCH prechod (až ~15 min, len na kontrolu)
python -m surebet.main --once

# Jeden LIVE sken – počká na prvú úplnú synchronizáciu (max 180 s)
python -m surebet.main --live-once
```

Sledovanie stavu LIVE počas behu:

```bash
# stav WS, odberov, čerstvosti a HTTP metrík (číta ingest_status.json)
./venv/bin/python -m surebet.ingestion status --json
```

Čo v ňom sledovať:

- `adapter.live.ws.state` = `CONNECTED` (inak kurzy z LIVE zámerne nejdu),
- `adapter.live.ws.subscriptions.overflow` = 0 (inak zvýš `FORTUNA_LIVE_MAX_FIXTURES`),
- `adapter.live.sync.metrics` = latencia snímok a správy/min (tu vidíš, ako často sa to reálne obnovuje),
- `adapter.prematch.http.metrics` = počet 429/5xx (tu spoznáš preťaženie).
- `adapter.prematch.coverage.detail_results` (všetky oprávnené PREMATCH udalosti) a
  `adapter.live.sync.snapshots.detail_results` (známe nezmazané LIVE udalosti v aktuálnej relácii)
  rozlišujú posledný výsledok REST detailu: `empty` = HTTP úspech s doslova prázdnym zoznamom,
  `nonempty` = neprázdny surový zoznam, `failed` = zlyhanie alebo nesprávny tvar detailu,
  `unconfirmed` = bez výsledku. Úspešný PREMATCH prehľad nenahrádza potvrdenie detailu.
  Počty nemenia menovateľ katalógu, nehovoria o počte stávkovateľných cien a LIVE `empty`
  môže súbežne existovať s trhmi prijatými cez WS.

---

## 5. Dva hrubé režimy obnovy PRE-MATCH (len ak by si chcel inú stratégii)

- `FORTUNA_MODE=balanced` (odporúčané) – detaily podľa blízkosti začiatku + dávkový prehľad hlavných trhov.
- `FORTUNA_MODE=light` – len prehľad hlavných trhov, 2× dlhšie intervaly (najmenej requestov).
- `FORTUNA_MODE=max` – dokola všetko podľa kapacity (najviac requestov, len ak Fortuna nereaguje 429).

---

## 6. Rýchla diagnostika „obnovuje sa to málo"

| Symptóm | Príčina | Riešenie |
|---|---|---|
| Šport vôbec nie je v paneli | nie je v `LIVE_SPORTS` | doplň ho tam (sekcia 2) |
| Kurzy sa menia len každých ~90 s | dorovnanie REST po strate WS správy | normálne správanie; častejšie idú zmeny priamo z WS |
| Všetko stojí, `ws.state` nie je CONNECTED, bez `terminal_reason` | WS sa odpojil / ticho > 25 s | kontrola siete; prechodná chyba umožní reconnect a nové REST snímky |
| `http.metrics` ukazuje 429/503 | odmietnutie alebo preťaženie servera | zastav meranie; nezvyšuj tempo, rešpektuj `Retry-After`, pred ďalším behom vyhodnoť príčinu |
| 401/403/challenge alebo `ws.terminal_reason` | terminálne odmietnutie prístupu | zastav beh; žiadne opakované varianty handshake, iné identity ani obchádzanie |
| PRE-MATCH mešká, `schedule.fit_scale` > 1 (pri `fit`) alebo `schedule.overloaded` | viac zápasov ako kapacita; pri `fit` sa všetky intervaly natiahnu rovnakým faktorom | zníž počet športov v `FORTUNA_SPORTS`, alebo prijmi pomalšiu obnovu; `freshness.refresh_gap_sec` ukáže skutočné medzery po pásmach |

---

## 7. Lokálny validačný dashboard (nie je to trvalý scanner)

Okrem scanneru existuje samostatný **validačný dashboard** – slúži na vizuálnu kontrolu
všetkých raw kurzov a automatické odhaľovanie neúplných/nesprávnych/neaktuálnych dát.
Je to odlišný proces a odlišný účel, **nestrkaj ich do jednej úlohy**:

| | Trvalý scanner (sekcia 3) | Validačný dashboard |
|---|---|---|
| Proces | `python -m surebet.main` (+ `surebet.web`) | `python -m surebet.fortuna_validation` |
| Beh | nepretržitý, celá ponuka | iba ohraničený validačný beh s limitmi |
| Zápis | `state.json`, história, Telegram | len vlastné `--storage` diagnostické súbory |
| Účel | surebety a upozornenia | kontrola, či scraper zbiera správne a úplné dáta |

```bash
./venv/bin/python -m surebet.fortuna_validation --port 8768 --storage /tmp/surebet-fortuna-validation
```

Dashboard: **http://127.0.0.1:8768/** (port 8765 má Tipsport receiver). Predvolene **OFFLINE** –
čítajú sa sanitizované fixtures, nič neide na Fortunu. Detail zápasu ukazuje **všetky raw trhy**
aj nenormalizované a SUSPENDED; **Compare** uvádza zdroj referencie a pri importe umožní nezávislé porovnanie;
v **Tests** spusti napr. *Full End-to-End Validation* (napr. 10 zápasov / 60 požiadaviek / 1 req/s).
LIVE požiadavky vznikajú v rozhraní dashboardu; 403/429 beh hneď zastaví.

⚠️ **Dôležité rozdiely:**

- **LIVE beh v sekcii Tests je ohraničený**, nie trvalé sledovanie celej ponuky. „Obnova 2 s"
  obnovuje zobrazenie, nie dáta z Fortuny. Nepretržitý zber do dashboardu poskytuje režim
  **Browser** s rozšírením (sekcia 8); priamy scanner zo sekcií 2–3 jeho pamäť nezdieľa.
- **Priamy validačný beh aj browser zber bežia oddelene od trvalého Fortuna scannera** –
  limity jednotlivých procesov sa nesčítavajú do spoločného limitu.
- Dashboard nepoužíva `.env`, neposiela Telegram ani nezapisuje produkčné súbory; závislé
  údaje sú len vo vlastnom `--storage`. Produkcii pracovný adresár nepoužívaj ako úložisko.
- Historický OFFLINE obsah (fixtures) overuje parser, nie aktuálnu ponuku Fortuny. Čerstvosť
  dnešných kurzov dokazuje až online snímka s doloženou aktuálnosťou a kontinuitou alebo ručná kontrola cez **Open in Fortuna**.

Detailný návod k dashboardu (porovnávacie dôkazy, limity, import referencií, browser/UI,
offline testy): `surebet/fortuna_validation/README.md`.

### Odporúčaný postup overenia po zmene kódu

1. Offline: `./venv/bin/python -m surebet.fortuna_validation.tests` a `./venv/bin/python -m surebet.fortuna_validation.e2e` – nič neide na Fortunu.
2. Dashboard OFFLINE: vizuálna kontrola raw trhov na velkom detaile (1 706 trhov / 2 796 outcomes).
3. Ohraničený online beh v **Tests** (napr. 10 zápasov / 60 požiadaviek / 1 req/s), keď scanner nebeží.
4. Následne reštartuj trvalý scanner (sekcia 3) a sleduj `ingest_status.json` cez `python -m surebet.ingestion status` (sekcia 4).

---

## 8. Automatický zber cez bežný Chrome a spoločný dashboard

Používateľov log dokladá Python WS handshake **403 od Cloudflare**, nie jeho presnú príčinu.
Browser variant nie je záruka prijatia; 403/challenge/blocked/STOMP ERROR sú terminálne. HTTP 429 iba zníži tempo na polovicu a pozastaví nové požiadavky podľa Retry-After, potom pokračuje.
Priamy Python runtime po 401/403/429 na info GET alebo WS handshake ukončí reconnect aj REST worker
a vyradí predchádzajúce LIVE ceny. Pri chybe WS handshake má `ws.last_error` iba triedu výnimky a HTTP kód;
hlavičky, cookies a telo handshake odpovede sa nelogujú. `ws.terminal_reason` uvádza dôvod
zastavenia; ďalší pokus vyžaduje reštart runtime. Timeout/500/503 samotného info GET
naďalej neblokuje pokus o WS handshake.


- Spustenie: `./venv/bin/python -m surebet.fortuna_validation --port 8768 --storage /tmp/surebet-fortuna-validation`.
- Jeden dashboard/receiver: **http://127.0.0.1:8768/**; samostatný port 8769 sa už nepoužíva.
- Rozšírenie: `surebet/fortuna_feed/chrome_extension`, párovanie cez **Browser**, token do popupu,
  potom výslovné **Start**. Adaptívny navigačný pool hľadá zápasy, jedna ďalšia zberová karta
  odoberá LIVE WS a sťahuje verejné REST detaily; stránky zápasov nemusíš otvárať ručne.
- V dashboarde sú všetky získané raw trhy, chyby, metriky, Compare a testy. BROWSER_REST kontroluje
  zachovanie natívnej odpovede parserom, nie nezávislé UI ani úplnosť celej skutočnej ponuky.
- Scanner/Telegram netreba. Export do `/odds/v1` (`BOOKMAKERS=fortuna` + `INGEST_REMOTE=fortuna=http://127.0.0.1:8768`) je oddelený a predvolene zatvorený;
  LIVE vyžaduje potvrdenú kontinuitu, PREMATCH vekovú bránu. Nepripájaj súčasne priamy `FORTUNA_LIVE=1` zber.

Kompletné kroky, limity, Stop a offline Chrome E2E: [Fortuna – spustenie](fortuna-spustenie.md).
Protokol a provider hranice: [browser feed](../surebet/fortuna_feed/README.md).
