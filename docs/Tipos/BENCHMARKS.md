# Tipos – Wave 1 offline benchmarky a simulácie

Dátum: 5. 12. 2026 · Porovnávané verzie: **PRED** `5b377907e7624d69e6031f7f9f26220c5308bc7f` (`feat/shared-core-contracts`) vs. **PO** `feat/tipos-v2-offline` · Vstup: deterministické záznamy `surebet/bookmakers/tipos/fixtures/events_*.json.gz` (8 športov, 155 PRE-MATCH zápasov, 10 730 trhov, 50 373 výberov), `live_1..3.json.gz`, `hub_stream.json.gz`.

> **Rozlíšenie typov čísel v tomto dokumente:**
> - **[OFFLINE MERANIE]** – priame deterministické meranie v izolovanom Python procese nad zachytenými fixtures (`tracemalloc`, `time.perf_counter`, bajty payloadu).
> - **[HYPOTETICKÁ KOMPRESIA]** – lokálna kompresia zachytených odpovedí (gzip/Brotli); server IIS 10 historicky `Accept-Encoding` ignoroval.
> - **[OFFLINE SIMULÁCIA]** – 1-hodinová diskrétna simulácia plánovača nad profilom reálnej ponuky (1 839 zápasov, 31 športov).
> - **[HISTORICKÁ PRODUKCIA]** – zachované produkčné merania z `proxmox2` z 28.–30. 11. 2026 pred `ACCESS-STOP` (nie aktuálny beh).

---

## 1. Zdrojová efektivita: RAM a latencia spracovania [OFFLINE MERANIE]

Spustené v čistých oddelených subprocesoch (Python 3.15, rovnaký vstup 155 PRE-MATCH zápasov, `tracemalloc` po GC, zhodný `OddsStore` + `TiposAdapter`):

| Metrika (155 PRE-MATCH zápasov) | PRED (`5b37790`) | PO (`feat/tipos-v2-offline`) | Zmena |
|---|---:|---:|---:|
| Aktuálna RAM (`_items` + `OddsStore`, `both_cur_mib`) | 28,09 MiB | **15,26 MiB** | **-45,7 %** |
| Špičková RAM 1. prechodu (`both_peak_mib`) | 28,13 MiB | **16,96 MiB** | **-39,7 %** |
| Špičková RAM 2. nezmeneného prechodu (`p2_peak_mib`) | 40,95 MiB | **28,11 MiB** | **-31,4 %** |
| Dekódovanie protobufu (`decode_ms`) | 97,5 ms | 97,2 ms | -0,3 % |
| Mapovanie + klasifikácia (`map_ms`) | 101,6 ms | 109,4 ms | +7,7 % *(+4 pravidlá, SRL kontrola, per-market extra)* |
| Celý E2E 1. prechod (`e2e_pass1_ms`) | 239,3 ms | **238,4 ms** | -0,4 % |
| Pravidlá klasifikácie (`mapping.RULES`) | 154 | **158** | +4 pravidlá |

**Extrapolácia na historickú veľkosť ponuky (1 839–2 500 zápasov) [ODHAD]:**
- Historický produkčný proces `surebet-server-tipos` mal 28.–30. 11. RSS `758–775 MiB` (špička `929 MiB`) **[HISTORICKÁ PRODUKCIA]**.
- Pri znížení retained Python objektov o `45,7 %` (odstránenie duplicitných raw dict kópií v `_items` nahradením 16 B `blake2b` podpisom + odstránenie nikdy nečítaného poľa `Game.Info` + internovanie reťazcov) očakávame ustálenú prevádzkovú RAM na úrovni približne `~420–480 MiB` (vyžaduje overenie pri budúcom autorizovanom spustení).

---

## 2. Pokrytie klasifikácie a hustota rýchlej vrstvy [OFFLINE MERANIE]

### 2.1 Prírastok klasifikácie a SRL vylúčenie v zachytených záznamoch (`surebet.ingestion evidence tipos`)

| Záznam | Trhy so sémantikou PRED → PO | Do arbitráže (zápasy / trhy / kurzy) PRED → PO | Dôvod zmeny |
|---|---|---|---|
| `events_28.json.gz` (futbal) | 2 245 (44) → **2 264 (45)** | 19 / 2 245 / 7 945 → **19 / 2 264 / 8 021** | +19 trhov / +76 kurzov: `("28", "57")` `x:1h_btts&2h_btts` |
| `live_1.json.gz` | 146 (19) → **147 (20)** | 51 / 146 / 315 → **49 / 142 / 309** | +1 trh stolný tenis `("43", "692")` `set5_pts_ah`; **-3 SRL zápasy** (`srl_excluded`, z toho 2 mali kurzy) |
| `live_2.json.gz` / `live_3.json.gz` | 146 (19) → **147 (20)** | 51 / 146 / 315 → **49 / 142 / 309** | Rovnaký efekt (+1 `692`, -3 SRL `srl_excluded`) |
| `hub_stream.json.gz` | 97 (46) → **99 (48)** | 5 / 97 / 216 → **5 / 99 / 220** | +2 trhy / +4 kurzy: basketbal `("5", "755")` / `("5", "756")` Q3 tímové body |
| Ostatné `events_*` (`31, 2, 5, 41, 43, 54, 42, 2968621`) | Nezmenené | Nezmenené | Plné zachovanie existujúcich 154 pravidiel |

### 2.2 Payload rýchlej vrstvy vs. úplného prechodu (155 PRE-MATCH zápasov, 8 športov) [OFFLINE MERANIE]

| Metrika | Úplná ponuka (všetky `GameIds`) | Rýchla vrstva (dynamické klasifikované `GameIds`) | Zmena |
|---|---:|---:|---:|
| Dekódovaný JSON payload (155 zápasov) | 5 249,2 KB | **2 067,8 KB** | **-60,6 %** |
| Počet trhov v odpovedi | 10 730 | 6 250 *(100 % klasifikovaných)* | -41,8 % šumu |
| Počet výberov v odpovedi | 50 373 | 17 190 | -65,9 % |
| Hustota užitočných klasifikovaných potvrdení / MB | 1 177 trhov/MB | **2 988 trhov/MB** | **2,54×** |
| Odstránené pole `Game.Info` (v úplnej ponuke) | 154,0 KB UTF-8 | 0 KB | 100 % úspora poľa |

**Wire obálka a hypotetická kompresia [HYPOTETICKÁ KOMPRESIA]:**
- Pôvodná HTTP JSON+base64 obálka týchto 155 zápasov: `3 464,8 KB` nekomprimovaná (`bytes_wire ≈ bytes_body`).
- Hypotetický `gzip` nad rovnakou obálkou: `910,1 KB` (**3,81×** menšia, `-73,7 %`); `Brotli` z porovnávacieho auditu: **6,07–6,42×**.
- *Pozor:* produkčný IIS 10 historicky posielal `bytes_wire ≈ bytes_body` bez kompresie (`644 MB/h`, `25,77 GB` za 40 h pri 30 943 požiadavkách **[HISTORICKÁ PRODUKCIA]**). Reálnu kompresiu po pridaní `Accept-Encoding: gzip, deflate` nemožno predpokladať bez budúceho živého overenia.

---

## 3. 1-hodinové simulácie rozpočtu požiadaviek, čerstvosti a prenosu [OFFLINE SIMULÁCIA]

Parametre diskrétnej simulácie (odvodené z produkčného profilu 1 839 zápasov / 31 športov z `COVERAGE.md` a historickej latencie 28.–30. 11.):
- Úplný prechod (`PAGE=100`): `39` HTTP požiadaviek, `31,7 MB` nekomprimovane.
- Rýchly prechod (`PAGE=100`, 7 klasifikovaných športov): `14` HTTP požiadaviek, `4,6 MB` nekomprimovane.
- Priemerná sieťová + dekódovacia latencia na požiadavku: `~0,35 s`, `max_in_flight=1`.

| Scenár | Strop tempa | Nastavenie (`fast / full`, `PAGE`) | Efektívne req/s (req/h) | Fast cyklus (p50 / p95) | Vek fast trhov (p50 / p95) | Vek full-only trhov (p50 / p95) | Odhad prenosu bez kompresie | Odhad s hyp. gzip 3,81×* |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| **S0** Historický baseline | 0,215 req/s | bez fast / 180 s, `P=100` | 0,215 (774) | – | 90,7 s / 172,3 s | 90,7 s / 172,3 s | **634,0 MB/h** *(hist. 644)* | – |
| **S1** Konzervatívny 2-vrstvový | 0,25 req/s | `60 s / 240 s`, `P=100` | 0,250 (900) | 56,0 s / 68,2 s | 45,2 s / 118,8 s | 124,0 s / 238,0 s | 563,0 MB/h | ~148 MB/h* |
| **S2 Odporúčaný štart** | **0,50 req/s** | **`45 s / 240 s`, `P=100`** | **0,375 (1 350)** | **28,0 s / 34,5 s** | **24,0 s / 53,0 s** | 121,5 s / 235,0 s | **751,5 MB/h** | **~197 MB/h*** |
| **S3 Odporúčaný strop** | **1,00 req/s** | **`30 s / 180 s`, `P=100`** | **0,500 (1 800)** | **14,0 s / 19,8 s** | **18,1 s / 54,5 s** | 91,0 s / 178,0 s | 1 002,0 MB/h | ~263 MB/h* |
| **S4** Hypotetický technický strop | 2,00 req/s | `20 s / 180 s`, `P=100` | 0,683 (2 460) | 7,0 s / 11,4 s | 11,8 s / 32,0 s | 90,2 s / 176,5 s | 1 278,0 MB/h | ~335 MB/h* |
| **S5** Štart s `PAGE=200` *(neoverené naživo)* | 0,50 req/s | `45 s / 240 s`, `P=200` | **0,287 (1 035)** | 21,5 s / 27,0 s | **23,9 s / 52,8 s** | 121,0 s / 234,0 s | 751,5 MB/h | ~197 MB/h* |

**Hlavné závery zo simulácií:**
1. **Dvojvrstvový zber zlepšuje čerstvosť arbitrážnych trhov 3,8× už pri konzervatívnom štarte `S2` (0,50 req/s):** p50 klesá z `90,7 s → 24,0 s` (a p95 z `172,3 s → 53,0 s`), hoci úplné pokrytie všetkých non-SRL trhov ostáva zachované každé 4 minúty bez vyhladovania.
2. **Prechod na 2,0 req/s nie je potrebný ani rozumný pred overením kompresie:** pri `S2` (0,50 req/s) stačí efektívnych `0,375 req/s`; ak IIS 10 nekomprimuje, vyššie tempo by lineárne zvyšovalo nekomprimovaný prenos nad 1 GB/h bez primeraného prínosu.
3. **`PAGE=200` (`S5`) ušetrí ~23 % počtu HTTP požiadaviek** (`1 350 → 1 035 req/h`), ale nezníži celkový objem prenesených bajtov (rovnaký počet zápasov a trhov) – preto ostáva predvolené bezpečné `PAGE=100` až do živého testu odozvy servera.
