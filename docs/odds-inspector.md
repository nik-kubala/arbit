# Inšpektor kurzov (`python -m surebet.inspector`)

Lokálny webový nástroj na kontrolu kurzov zo zbernej vrstvy (`surebet/ingestion`): záložka pre každú
zapnutú stávkovku, strom šport → súťaž → zápas, kanál zmien v reálnom čase, detail zápasu s pohybmi kurzov,
stavom trhov a dôvodmi (ne)zaradenia do arbitráže, diagnostika a ručné hľadanie arbitráží.

Inšpektor **nič nezbiera**. Číta iba exporty `/odds/v1` lokálnych procesov (scanner s `INGEST_SERVE=1`,
`python -m surebet.ingestion serve`, receiver Tipsportu, dashboard Fortuny, devsource). Otvorenie stránky
nespustí scraping ani žiadnu požiadavku na stávkovku. Neposiela Telegram, nepodáva tikety.

## Spustenie

```bash
source venv/bin/activate

# 1) zber: scanner s exportom (alebo samostatný zber bez scannera)
INGEST_SERVE=1 python -m surebet.main                  # BOOKMAKERS z .env, export na 127.0.0.1:8770
#   alebo: python -m surebet.ingestion serve           # len zber adaptérov z BOOKMAKERS + export

# 2) inšpektor v druhom termináli
python -m surebet.inspector                            # http://127.0.0.1:8790
```

Ďalší zberač v inom procese alebo vetve (napr. TIPOS z vetvy `feat/tipos-ingestion`, ktorý v tejto vetve nie je):

```bash
# terminál A – worktree vetvy s adaptérom TIPOS (zber robí tento proces, nie inšpektor)
BOOKMAKERS=tipos python -m surebet.ingestion serve --port 8772
# terminál B – inšpektor v tomto worktree
python -m surebet.inspector --export http://127.0.0.1:8772
```

Voľby: `--port` (8790), `--host` (len localhost; iná adresa vyžaduje vlastnú ochranu), `--export URL`
(opakovateľné), `--only-export` (ignoruje `BOOKMAKERS`/`INGEST_REMOTE`, číta len zadané exporty),
`--history-dir` (`inspector_history` v pracovnom adresári), `--retain-days` (30), `--retain-mb` (2048 na stávkovku).
Token pre vzdialené exporty: `INGEST_REMOTE_TOKEN` (hlavička `X-Odds-Token`).

### Testovacie dáta bez stávkovky

```bash
python -m surebet.inspector.devsource --demo                 # syntetické DemoBetA/DemoBetB na :8771
python -m surebet.inspector.devsource --replay tipsport      # zaznamenané dáta adaptéra, posunuté do „teraz“
python -m surebet.inspector --only-export --export http://127.0.0.1:8771
kill -HUP <pid devsource>                                    # simulovaný reštart zberača (nová epocha)
```

Devsource je lokálny `OddsStore` + `wire`, plnený cez `BatchBuilder` ako skutočný adaptér. `--demo` obsahuje
jeden skutočný surebet (1X2) a pasce, ktoré surebet byť nesmú: iná čiara totals, trh vrátane predĺženia,
pozastavená dvojitá šanca, starý kurz, trh bez overeného významu, simulovaný výpadok LIVE zdroja. `--replay`
používa `recorded()` z `surebet/bookmakers/<kľúč>/tests.py` a kurzy mení deterministicky – nie sú to živé dáta.

## Ako to funguje

```mermaid
flowchart LR
  A[adaptér / zberač] --> S[(OddsStore zberača)]
  S -- "/odds/v1 sources + changes (kurzor epoch/seq), vlákno na každý zdroj" --> H[Hub: dráha na stávkovku]
  H --> L1[dráha TIPOS: OddsStore + Tracker + SQLite]
  H --> L2[dráha Fortuna: OddsStore + Tracker + SQLite]
  L1 & L2 -- "/api/stream?bk (SSE, id = seq dráhy)" --> UI[prehliadač]
  L1 & L2 -- "/api/feed (stránkovanie z disku), /api/tree, /api/event, /api/diag" --> UI
  L1 & L2 --> R[ArbSearch: bridge.export → merge_sources → find_surebets]
```

- **Záložky stávkoviek**: `BOOKMAKERS` (identita z `INFO.bookmaker`) ∪ stávkovky, ktoré práve hlási niektorý
  export. Zapnutá stávkovka bez dát je „nedostupná“/„čaká“, nie skrytá; stávkovka mimo `BOOKMAKERS` zmizne,
  keď ju export prestane hlásiť. Nový adaptér nepotrebuje zmenu frontendu.
- **Dráhy stávkoviek**: každá stávkovka (identita `INFO.bookmaker`) má vlastný `OddsStore`, `Tracker`, zámok,
  číslovanie záznamov (seq), históriu na disku a štatistiky. Každý zdroj (export × stávkovka × zdroj) číta
  vlastné vlákno s vlastným kurzorom; záplava zmien jednej stávkovky nezdrží čítanie ani nezmaže históriu inej,
  výpadok exportu jednej stávkovky nemení stav ostatných. Technické zdroje jednej stávkovky (napr. PREMATCH
  a LIVE) zostávajú v jej dráhe oddelené menom zdroja; rodina (`book_family`) rozhoduje len v arbitráži.
- **Čítanie exportov**: lokálne, bez limitov stávkoviek a bez požiadaviek na stávkovky. Do 5 s od poslednej
  zmeny sa zdroj číta každých 0,2 s, inak raz za 1 s. Kontrakt je stavový: kurzor `changes` vráti posledný stav
  zmenených zápasov, takže viac tikov medzi dvoma čítaniami je jedna zmena (nie dôkaz medzistavov). Nezmenené
  trhy sa neparsujú ani nevalidujú znova (vyrovnávacia pamäť podľa surového tvaru).
- **Kontinuita**: hub drží kurzor `(epoch, seq)` na každý zdroj a dávky aplikuje do `OddsStore` dráhy
  (rovnaké pravidlá použiteľnosti ako scanner). Medzera alebo odmietnutá dávka → záznam „medzera“, zdroj
  nepoužiteľný, ďalšie čítanie je snímka. Nová epocha (reštart zberača) → záznam „resynchronizácia“ a zmeny
  voči poslednému známemu stavu označené `rs`. Rozdiel hodín nad `MAX_CLOCK_SKEW_SEC` → zdroj nepoužiteľný.
- **Kanál zmien**: `Tracker` porovnáva po sebe idúce stavy zápasu (kontrakt je stavový). Druhy: nový/odstránený
  zápas, stav, skóre, LIVE, nový/odstránený/pozastavený/znovu otvorený/redefinovaný trh, nový/odstránený výber,
  rast/pokles/stiahnutie kurzu, udalosti zdroja. Zmena významu (`semantics`, `type_id`, názov) pod tým istým ID
  je redefinícia – nikdy sa nevykreslí ako pohyb kurzu. Úvodná snímka je jeden súhrnný záznam.
- **SSE** `/api/stream?bk&epoch&after` – prúd jednej stávkovky, len nové záznamy (`id` = seq dráhy). Prehliadač
  pri výpadku pokračuje cez `Last-Event-ID` a server dočíta zmeškané záznamy z disku. Pri dlhom výpadku (viac ako
  2 000 záznamov) alebo ak záznamy medzičasom zmazala retencia, server pošle `gap` a klient ponúkne „Načítať
  staršie“ (stránkovanie `/api/feed?bk&before&limit&kinds&sp&live&fid&src`). Epocha kanála je uložená v histórii,
  takže reštart inšpektora ju nemení; iná epocha znamená zmazanú alebo vymenenú históriu.
- **Prehliadač**: posledných 1 500 záznamov na stávkovku (po „Načítať staršie“ max. 5 000), staršie z disku na
  požiadanie aj s filtrami. Kým je kanál pozastavený alebo odrolovaný nižšie, zoznam sa nemení (živý tok by
  odrezal práve čítané staršie záznamy); návrat hore načíta najnovšiu stranu z histórie. Prepnutie záložky
  nezahodí kanál, filtre ani navigáciu stávkovky; po návrate sa dočíta, čo pribudlo. Nové riadky sa vkladajú
  dávkovo raz za snímku obrazovky.
- **Detail zápasu**: aktuálne trhy zoskupené podľa významu, filter a vyhľadávanie, predchádzajúci kurz len ak
  bol skutočne pozorovaný, vek kurzu (počíta prehliadač, korekcia na hodiny servera), „Nové“ 120 s od
  pozorovania inšpektorom, „Pozastavené (zdroj)“ vs. „neaktuálny (odvodené)“ podľa `max_age`, odstránené trhy
  a výbery ešte 30 min ako „odstránené“. Spodné karty: zmeny zápasu (z histórie na disku, staršie na požiadanie),
  normalizácia a arbitráž (`bridge.describe`),
  identita a časy, surový zápas v tvare kontraktu.
- **Odkaz na stávkovku**: len `Fixture.url` od zdroja. Ak chýba, zobrazí sa hlavná stránka z `BookmakerInfo.site`
  s vysvetlením, inak nič. Odkazy sa nikdy neskladajú.
- **Arbitráž**: len ručne tlačidlom, ak majú aspoň dve rôzne rodiny (`arbitrage.book_family`) použiteľný zdroj.
  Každé 2 s: `bridge.export` (len overené trhy, použiteľné zdroje, expirácia) → `matcher.merge_sources` →
  `arbitrage.find_surebets` s limitmi scannera (`MIN_PROFIT`/`LIVE_MIN_PROFIT`, `MAX_PROFIT`, `MAX_ODDS_AGE_MIN`,
  `LIVE_MAX_AGE_SEC`, `LIVE_SPORTS`, `STAKE_ROUND`). Príležitosť, ktorá zmizne, ostane 10 min ako „zaniknutá“
  s dôvodom (zmena kurzu, pozastavenie, odstránenie, expirácia, nepoužiteľný zdroj).

## Uchovávanie dát

| Čo | Limit |
|---|---|
| História zmien (disk) | SQLite (WAL) súbor na stávkovku v `--history-dir`; retencia `--retain-days` (30 dní) a `--retain-mb` (2 048 MB) pre každú stávkovku zvlášť – najstaršie záznamy sa mažú po dávkach raz za minútu |
| Kanál v pamäti servera | 5 000 posledných záznamov na stávkovku (rýchly prúd; staršie sa čítajú z disku) |
| Zápis na disk | dávkovo každých 0,25 s; fronta max. 200 000 záznamov na stávkovku, potom čítanie tej stávkovky počká (spätný tlak), ostatné nie |
| Kanál v prehliadači | 1 500 záznamov na stávkovku, po „Načítať staršie“ max. 5 000 |
| Odstránené zápasy, trhy a výbery | 30 min, max. 300 trhov na zápas |
| Zmeny jedného zápasu v detaile | 200 na stránku, staršie z disku |
| Zaniknuté arbitrážne príležitosti | 10 min, max. 200 |

Záznam má na disku približne 0,4–0,8 kB vrátane indexov (namerané na syntetickom LIVE zaťažení: 300 s,
212 413 záznamov → 89,9 MB), teda 2 GB ≈ 2,5–5 mil. zmien.
Po reštarte inšpektora história zostáva a číslovanie pokračuje. Aktuálny stav sa načíta novou snímkou
z exportov a porovná sa len so stavom po tejto snímke: zmeny počas vypnutia inšpektora nie sú známe a úvodný
záznam to výslovne uvádza. História nikdy nie je zdrojom aktuálnych kurzov.

## Obmedzenia

- Stavový kontrakt: medzi dvoma čítaniami (0,2–1 s) sa viac tikov toho istého kurzu zlúči do jednej zmeny.
- Čas „Nové“ je čas pozorovania zberačom (`observed_at`), resp. inšpektorom; nie je to čas, keď trh vypísala
  stávkovka.
- Ručná arbitráž nepoužíva stavový LIVE filter scannera (`main._live_filter`: pauza po góle a pod.), preto môže
  ukázať LIVE príležitosť, ktorú by scanner neposlal.
- Pozorovania inšpektora nie sú nezávislý dôkaz správnosti kurzu ani pravidiel trhu. Overenie: tlačidlo
  „Otvoriť u stávkovky“ a porovnanie so stránkou, prípadne nezávislý záznam.
- Inšpektor počúva len na localhoste (kontrola `Host`, POST len s rovnakým `Origin`); nemá prihlasovanie.
