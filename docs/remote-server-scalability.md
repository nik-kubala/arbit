# Škálovateľnosť: smer 100 stávkoviek

Baseline: `18f69f0` (`feat/remote-server-optimization` = nasadený `ff962f3` + dokumentácia). Vetva `feat/remote-server-scalability`. Nič sa nenasadzovalo, žiadne požiadavky na stávkovky ani PulseScore; všetko offline na Apple M4 (10 CPU, 24 GiB), Python 3.11.15, ak nie je uvedené inak. RSS je macOS `ru_maxrss`/`ps rss`, nie linuxový `memory.current`.

Rozlišujeme: **merané** (príkaz nižšie, rovnaký vstup pred/po), **odhad** (výpočet z meraných jednotkových nákladov) a **hypotéza** (neoverené).

## Zhrnutie

- Scanner je jediný proces s jedným GIL a v každom cykle prepočíta všetko: párovanie všetkých reprezentácií a arbitráž všetkých trhov, PREMATCH aj LIVE. Pri 100 knihách to bol hlavný blok: syntetický PREMATCH cyklus trval 458 s (merané, baseline). Po zmenách 104 s pri identickom výstupe – stále nad `INTERVAL_SEC=60`.
- Najväčšie úzke miesta boli kvadratické v počte kníh na zápas: dvojice kurzov v `_pair`, DP stavy `_axis_covers`, opakované `markets.parse`, a v párovaní hypotézy nad všetkými dvojicami surových zápasov s tou istou predponou mena. Opravené exaktne (rovnaké skupiny, hypotézy, rozhodnutia aj surebety vrátane výberu nohy pri zhodnej cene).
- Nájdená a opravená chyba správnosti: legacy LIVE párovanie (zdroje bez `start`) dávalo podľa `PYTHONHASHSEED` iné hypotézy (8 kníh: 24 vs 25, 100 kníh: iné skupiny aj surebety).
- Prenos a Inspector mali chyby, ktoré sa prejavia až pri mnohých knihách: obnova lease neskorým doručením, blokovanie LIVE pomalým producentom, kvadratické skladanie NDJSON riadku, `/sources` O(B²E) pod zámkom, trvalé obsadenie dráh Inspectora, prekročenie stropu histórie, heartbeat jednej knihy za deltou inej. Opravené s regresnými testami.
- Zber: strata strany Niké vymazala zápasy, fronta bet365-cdp bola neohraničená, plán gateway skladal cudzie zápasy pod zámkom O(G²E), Stake rotácia mohla vyhladovať katalóg, šablóna sľubovala 1 req/s, ale nenastavovala ho.
- 100 kníh na jednom procese scannera nie je realistických ani po zmenách. Potrebné: sharding scannera (šport, pri futbale aj dátum), inkrementálna arbitráž iba nad zmenenými skupinami a viac strojov pre zber.

## Merací nástroj

`tools/scale_bench.py` (nový). Heterogénne syntetické knihy, nie kópie jednej knihy:

- unikátnych zápasov `(3000 + 170·B)·scale` (LIVE ×0,15); športy futbal 55 %, tenis 15 %, basketbal, hokej po 10 %, volejbal a esport po 5 %;
- tiery súťaží A/B/C, 14 regiónov, veľké/stredné/malé knihy s rôznym pokrytím (domáce súťaže regiónu), 4 % exkluzívnych zápasov na knihu;
- 70/28/9 trhov na zápas podľa veľkosti knihy × tier × lognormál; 1X2, DC, DNB, totals a handicapy s viacerými čiarami;
- odlišné mená (diakritika, prípony, `FK`, skratky, veľké písmená), 1 % prehodených strán (vrátane znamienka handicapu), posun začiatku, 35 % kníh nesie referenciu Sportradar;
- ceny z jedného konzistentného modelu pravdepodobnosti (čiary spolu súhlasia), šum knihy, marža 4,5–8,5 %, 0,2 % odľahlých cien, 2 % pozastavených trhov, 1 % expirovaných kurzov;
- ďalší cyklus: PREMATCH 3 % / LIVE 40 % zápasov ako nové objekty (ako bridge), 1 % trhov zmizne, pozastavenia, 30 % trhov pohne cenou so zachovanou maržou;
- cyklus kopíruje `scan_once`: `resolve` → PREMATCH filter → `find_split(1.0, −1.5)` → dve `classify_opportunities` (normálne + `exclude` tichých kníh) → `--recomputes` × ďalší úplný classify (overovanie). LIVE: `min_profit 3`, `max_age 30 s`. LIVE reprezentácie majú `start_real` ako z bridge (`bridge.py:170`); `--legacy-live` meria zdroje bez začiatku.
- digest: SHA skupín, hypotéz (+dôvody), rozhodnutí a všetkých surebetov (trieda, členovia, trh, zisk, dôvody, nohy, vklady). `--compare` hlási `zhoda`.

```
PYTHONPATH=<checkout> python tools/scale_bench.py --sweep 8,25,50,100 --scale 0.25 --cycles 2 --recomputes 2 --out /tmp/sw
PYTHONPATH=. python tools/scale_bench.py --compare /tmp/sw-base.50.json /tmp/sw-new.50.json
```

Obmedzenie: `scale 0.25` má 280 (8 kníh) až 1 213 (100 kníh) zápasov na knihu a ~45 kurzov na zápas. Reálne veľké knihy majú viac: Fortuna 2 083 objavených zápasov, Tipos pri plnom zbere 1 713 zápasov/677 342 kurzov. Plná hĺbka je teda zhruba 4–8× viac kurzov na zápas; extrapolácie nižšie s tým počítajú ako s odhadom.

## Pred / po: scanner PREMATCH (merané)

`--scale 0.25 --cycles 2 --recomputes 2`, cyklus 0, ms, nové = `f4e0125`. Všetky veľkosti a oba cykly `zhoda=True`. Počas behu bežali súbežne brány integrácie, časy sú preto skôr horná hranica.

| Kníh | Reprezentácií | Kurzov | resolve | find_split | classify (2×) | prepočet (2×) | Spolu | Peak RSS MiB |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 8 | 2 239 | 108 831 | 241 → 213 | 1 844 → 760 | 1 424 → 290 | 5 395 → 1 088 | 8 905 → 2 352 | 126 → 120 |
| 25 | 11 388 | 502 414 | 1 710 → 1 188 | 7 089 → 2 940 | 5 009 → 1 028 | 19 228 → 3 542 | 33 035 → 8 698 | 461 → 412 |
| 50 | 34 265 | 1 477 795 | 8 802 → 5 033 | 22 995 → 8 204 | 14 383 → 3 091 | 46 111 → 9 972 | 92 290 → 26 300 | 1 405 → 1 160 |
| 100 | 121 282 | 5 159 622 | 108 246 → 25 786 | 115 249 → 29 508 | 53 730 → 11 369 | 180 599 → 37 460 | 457 823 → 104 123 | 5 134 → 4 479 |

Cyklus 1 (zmenené dáta, teplé cache): 100 kníh 487 491 → 101 730 ms, resolve 127 928 → 21 093 ms. Skupín 961/2 574/5 242/12 408, hypotéz 64/665/2 073/5 711, surebetov (bežné/tiché) 15/12, 77/72, 382/319, 1 656/1 478 – rovnaké pred aj po.

Rast: arbitráž (find_split + classify) je po zmene lineárna v počte kurzov – 9,6/7,9/7,6/7,9 µs na kurz pri 8/25/50/100 knihách, dva overovacie prepočty ďalších ~7 µs; predtým 30/24/25/33 µs, rástla s počtom kníh na zápas. `resolve` ostáva superlineárny: 50 → 100 kníh 3,5× reprezentácií, 5,1× času (exponent ~1,3, teplý cyklus ~1,5; baseline ~2,0). Príčina: dvojice surových zápasov rôznych skupín v rovnakom 15-min okne a s rovnakou predponou mena sa stále posudzujú jednotlivo (`matcher._hypotheses`).

Rast pamäte pri opakovaných aktualizáciách (25 kníh, 12 cyklov, `ps rss` po `gc.collect`): baseline 437 → 444 MiB, nové 402 → 402 MiB. Bez rastu; cache mien sú ohraničené LRU (pri reálnom pribúdaní mien sa naplnia po svoj strop).

## Pred / po: LIVE (merané)

`--live --scale 0.25 --cycles 3 --recomputes 0`, `start_real` ako z bridge, ms (cyklus 0 / cyklus 2), nové = `f4e0125`. Všetko `zhoda=True`. `LIVE_INTERVAL_SEC = 3`.

| Kníh | Reprezentácií | Kurzov | resolve | classify (2×) | Spolu | Peak RSS MiB |
|---:|---:|---:|---:|---:|---:|---:|
| 8 | 363 | 18 527 | 85 → 66 / 24 → 20 | 629 → 110 / 662 → 110 | 714 → 176 / 685 → 130 | 47 → 45 |
| 25 | 1 634 | 71 776 | 631 → 458 / 278 → 207 | 1 329 → 265 / 1 609 → 268 | 1 961 → 723 / 1 887 → 475 | 111 → 100 |
| 50 | 4 986 | 215 158 | 4 587 → 2 218 / 3 076 → 1 195 | 3 887 → 716 / 3 990 → 738 | 8 474 → 2 933 / 7 066 → 1 933 | 340 → 284 |
| 100 | 18 649 | 801 750 | 63 462 → 22 345 / 55 330 → 17 213 | 13 569 → 2 322 / 10 166 → 2 486 | 77 031 → 24 666 / 65 496 → 19 700 | 2 292 → 1 883 |

LIVE párovanie je drahšie na reprezentáciu než PREMATCH: všetky LIVE zápasy začali v posledných ~100 min, takže okno ±15 min obsahuje veľkú časť všetkých LIVE reprezentácií a LIVE kandidáti nemajú bránu predpony mena (zmena by menila výsledok). Pri 25 knihách sa LIVE cyklus zmestí do 3 s, pri 50 knihách 1,9–2,9 s samotný výpočet (bez zberu a ďalšej práce), pri 100 knihách je ~7× pomalší než interval.

Legacy LIVE (zdroje bez začiatku, kandidáti iba podľa predpony v celom športe; `--legacy-live`, 100 kníh, merané pred `7ea3428`): resolve 198 → 169 s (cyklus 0); baseline je navyše nedeterministický.

## Existujúce nástroje (merané, rovnaký vstup)

`tools/remote_deployment_bench.py --profile combined --rounds 4` (`PYTHONHASHSEED=0`, PYTHONPATH baseline vs nové): `--compare` → „rovnaké dáta, stav a výstup scannera“. Snímka read 518 → 273 ms, apply 34,1 → 25,9 ms, merge 7,8 → 7,0 ms, arbitráž 0,57 → 0,45 ms, RSS čitateľa 102 → 96 MiB, producent 142 → 134 MiB.

`tools/dashboard_load.py --fixtures 2000 --markets 20 --rounds 10`: snímka srvA 1,15 → 0,93 s (1 746 → 2 156 zápasov/s), delta 10 % 207 → 208 ms, resolve 8,4 → 6,4 ms, export pre arbitráž 488 → 486 ms, `/api/*` 5–12 ms bez zmeny (v šume). 76 002 čakajúcich riadkov histórie, 0 zahodených.

## Nálezy a stav

P = priorita (P0 kritická … P2), D = istota.

| P | Oblasť | Nález | Dôkaz | Stav |
|---|---|---|---|---|
| P1 | arbitráž | `_pair` (crossot, dnb_cross, čiary) skúšal všetky dvojice kurzov O(Qa·Qb) | cProfile 25 kníh; `arbitrage.py` `_pair` | exaktné orezanie na top dve rodiny (`_top_families`), O(B) |
| P1 | arbitráž | `_line_pairs` volal `markets.parse`/`full_win` 1,27 M× a prepočítaval maximá O(K²·B) | cProfile 8 kníh: 6,5 s z 9,1 s | LRU na čisté funkcie, predpočet pre kľúč |
| P1 | arbitráž | DP `_axis_covers` mal stavy O(F²) | cProfile 25 kníh, `_chain` 3,3 s | iba lídri rodín nad druhou najlepšou cenou (`_family_leaders`) |
| P2 | arbitráž | tieňová kontrola (`consistency.shadow`) pre všetky zápasy, hoci sa použije len pri surebete | `classify_opportunities` | lenivý výpočet |
| P1 | párovanie | `_hypotheses`: každá dvojica surových zápasov z rovnakého okna + frozenset všetkých dvojíc členov skupiny (100 kníh ≈ 4 950 dvojíc/zápas), triedenie 4,3 M dvojíc | profil 100 kníh 134 s, `sorted` 33 s | invertovaný index predpôn, mapa člen→skupina, memo dôvodov podľa podpisu, bez triedenia |
| P1 | párovanie | `merge_sources`: `m not in cands` porovnával dataclass `Event` (8,2 M `__eq__`, 3,5 s pri 50 knihách) | cProfile | identita + index predpôn |
| P1 | správnosť | legacy LIVE: poradie kandidátov z iterácie `frozenset` → výsledok závisí od `PYTHONHASHSEED` | 12 seedov: 2 dali 24 hypotéz, ostatné 25 | poradie podľa vzniku skupiny; test `matching_tests.Live.test_legacy_live_independent_of_hash_seed` |
| P2 | pamäť | `Quote` bez `__slots__` | tracemalloc 200 k kurzov 245 → 197 B | `@dataclass(slots=True)` |
| P1 | párovanie | `_similarity` LRU (1 M) nad surovými menami: pri 100 knihách LIVE ~1,9 M kľúčov/cyklus → cache sa cyklicky vytláčala, každý teplý cyklus znova `SequenceMatcher` | 100 kníh LIVE: 1,78 M missov aj v teplom cykle, resolve CPU 30,7/29,6/30,0 s | cache nad normalizovanými menami (`_sim_normed`, 2 M): 1,09 M kľúčov, teplý cyklus 0 missov, CPU 22,4/16,9/17,5 s; RSS 1 928 → 1 948 MiB |
| P1 | prenos | lease zdroja sa predĺžil neskorým doručením (počítal sa od prijatia) | test: platnosť +2 s, druhý stream +5 s → kurz platný o 5 s dlhšie | lease od pečiatky producenta (`store.py`) |
| P1 | prenos | pomalý producent blokoval celý `RemoteAdapter.collect()` a tým LIVE (timeout 5,60 s) | test: fetch 10 016 → 202 ms | paralelné streamy, aplikácia po streame, LIVE čaká max. 1 s, PREMATCH 20 s na čerstvé kolo |
| P2 | prenos | NDJSON riadok skladaný `pending + chunk` (kvadraticky) | 16 MiB riadok 1 920 → 26 ms | `bytearray` |
| P1 | prenos | `/sources` skladal všetky zápasy pod globálnym zámkom, O(B²E) | 100 kníh × 1 000: 5,5 ms → 0,007 ms | iba katalóg kľúčov |
| P2 | prenos | kurzor po zániku a znovuvytvorení zdroja | test | `base_rev` → nová snímka |
| P1 | Inspector | kapacita dráh sa neuvoľnila po zabudnutí streamu (65. kniha trvalo odmietnutá) | test | `Hub.admit/release` |
| P1 | Inspector | strop histórie ignoroval práve zapisovanú dávku (20 → 100 riadkov pri chybe SQLite) | test | počíta `pending + flushing` |
| P1 | Inspector | heartbeat knihy B čakal za veľkou deltou knihy A pod zámkom inštancie; čas čakania sa počítal ako `clock_skew` | test: 10 s → kniha B nepoužiteľná | až 4 pracovníci po knihách, skew od príchodu |
| P2 | Inspector | `_record` skladal mapu rodín pre každú príležitosť | `arb.py` | raz za beh |
| P2 | zber | Niké: stratená strana 0 + doručená posledná → zápasy odstránené | test `removed=('A',)` | odstránenie iba pri súvislých stranách 0…posledná |
| P1 | zber | `tools/bet365-cdp/queue.mjs`: strop iba pri opakovaní po chybe, pomalé 200 → neohraničená fronta | mock 350 položiek | strop počtu aj 64 MiB, `dropped` v `/status` |
| P1 | zber | `cdp_gateway` plán: zoznam cudzích zápasov pre každú stránku pod zámkom, O(G²E) | Stake.plan 30,8/77,6/186/276 ms pri 5/10/20/40 zdrojoch | cudzie zápasy raz za plán mimo zámku, Stake index podľa športu a času: 1,7/3,5/7,2/17,9 ms; `source.plan` ostáva pod zámkom brány (doxxbet/synottip nemajú vlastný zámok) |
| P2 | zber | `stake.mjs`: prioritné detaily vyhladovali katalóg a rotáciu | simulácia 600 s: 0/0/0 → 5/200/20 | striedanie |
| P1 | prevádzka | `deploy/automat/prematch.json` nenastavoval 1 req/s, triedy majú Niké 5, DOXXbet 1,2, Stake 2, Synottip 5 | kód | šablóna 1 req/s; existujúci `config.json` deploy neprepisuje (`deploy/bin/surebet-release`), na serveri treba upraviť ručne |

Regresie zachytené pri overení vlastných zmien (opravené v `c10a9b1`, s testami):

- `/odds/v1/sources` po zmene na `OddsStore.catalogue()` zlyhal pre export, ktorý má len `sources()`/`changes()` (brána skillu bookmaker-integration) – všetkých 8 brán integrácie padlo. `catalogue()` ostáva rýchlou cestou, inak sa použije `sources()`.
- Plán gateway mimo zámku volal `source.plan` súbežne s `accept`; doxxbet a synottip iterujú svoj stav bez vlastného zámku („dictionary changed size during iteration“ → prázdny plán). Upload počas skladania plánu navyše nezneplatnil cache (značka `-inf`), plán mohol byť 5 s starý. `source.plan` beží znovu pod zámkom brány, invalidácia cez generáciu.

Nezávislá kontrola vetvy (read-only agent, diff `18f69f0..bab3bf4`): bez P0; engine exaktný aj v rozdielovom teste 4 000 zápasov (3 252 surebetov vrátane 646 trojnohých reťazí, zhodný digest). Opravené z jej nálezov:

- P1: strop 64 aktívnych stávkoviek a 64 prúdov na inštanciu bol konštanta – 65. kniha 100-knihovej flotily by bola odmietaná pri každej obálke. Nové voľby Inspectora `--max-books` a `--max-streams` (predvolene 64, správanie bez zmeny).
- P2: plán gateway použil zoznam zakázaných stránok spred skladania; stránka, ktorá počas skladania nahlásila 403, mohla byť v tej odpovedi ešte plánovaná. Filtrovanie a `disabled` sa berú po skladaní (test `test_denial_during_plan_build_applies_to_same_response`, na pôvodnom kóde padá).
- P2: čítacie vlákna `RemoteAdapter` (ThreadPoolExecutor) držali ukončenie procesu až do timeoutu čítania (60–120 s; systemd `TimeoutStopSec`). Démonické vlákna s rovnakým stropom `MAX_PARALLEL` (test `test_wire_hung_stream_does_not_delay_process_exit`; proces s visiacim 30 s čítaním končí za 0,10 s).
- P2: komentár a docstring `fleet._run` preháňali izoláciu – viac ako 4 knihy v obálke zdieľajú vlákno.

Ponechané (zdokumentované): čítacie vlákna zdieľajú HTTP klienta `RemoteAdapter` – v prevádzke je to modul `requests` (každé volanie vlastná session, bez rizika; bez keep-alive), zdieľaný `requests.Session` by vznikol iba pri explicitne podanom `http=`; dvojité započítanie zapisovanej dávky v okne chyby zápisu histórie (zahodí sa nanajvýš záznam pod stropom, fail closed); `ready()` ostane nepravdivé po prerušenom kole (ohraničené `ready_timeout`); lease sa skráti o ≤5 s, keď hodiny producenta zaostávajú (zámerne, nikdy sa nepredĺži).

Zámerne nezmenené (nie sú exaktné alebo nemajú dôkaz prínosu):

- Overovací prepočet (`main.py` `compute()` volaný z `_verify_bet365`, `_verify_books`, `_verify_ingest`) a druhý `classify` s `SILENT_BOOKS` ostávajú celé. `flipped_books` hlasuje nad čerstvými kurzami a tieňová kontrola je mediánová – odobratie kurzu môže vytvoriť surebet v inak nedotknutom zápase, a `_fresh` závisí od času. Prepočet iba dotknutých zápasov by nebol ekvivalentný.
- Bridge (`ingestion/bridge.py` `export`) skladá nové `Event`/`Quote` pre každý zápas pri každom exporte: `Quote.expires = min(at + max_age, deadline)` a deadline zdroja sa mení s každým heartbeatom. Znovupoužitie objektov by vyžadovalo oddeliť platnosť zdroja od kurzu v engine. Bridge je ~1,3 µs/kurz voči ~11 µs/kurz v engine (~10 % cyklu).
- `MatchStore` párovanie nezrýchľuje (50 kníh: 6,8/6,4/5,0 s bez neho, 8,1/7,2/6,6 s s ním).
- Anchor-conflict hypotéza v legacy LIVE závisí od toho, či zlúčenie dvojicu navštívilo pred `break`. Oprava mení sémantiku párovania – patrí k rozhodnutiu o stratégii párovania (`docs/ARBITRAGE_ENGINE_IMPROVEMENT_PLAN.md` na vetve `plan/arbitrage-engine-improvements`).
- Cache podobnosti mien je ohraničená (2 M normalizovaných dvojíc, ~200–250 MB pri naplnení). Pri reálnej rozmanitosti mien 100 kníh sa môže znova zaplniť; potom treba párovanie na úrovni skupín (bod 2 nižšie), nie väčšiu cache.
- Publisher serializuje veľké snímky dvakrát a každý čitateľ `/changes` serializuje vlastnú odpoveď; 64 MiB limit príjmu Inspectora je nastaviteľný (`--max-body-mb`), snímka 2 000 × 80 trhov má ~75 MiB.

## Ako rastú náklady

| Zložka | Rast | Poznámka |
|---|---|---|
| natívny zberač | lineárne s knihami, nezávislé procesy | ~186 MiB načítaný producent (Fortuna, proxmox2) |
| prehliadačový zberač | lineárne s profilmi | 1,55 GB + 0,56 jadra na profil s 5 stránkami (staging) |
| prenos, OddsStore | lineárne v zápasoch × trhoch | ~149 MiB na 1 000 zápasov s 80 trhmi v čítači (odhad z offline merania) |
| `merge_sources` | ~lineárne v reprezentáciách × kandidáti v okne a predpone | |
| `_hypotheses` | superlineárne: dvojice rôznych skupín v okne a predpone | hlavný zvyšný nelineárny člen |
| arbitráž | lineárne v kurzoch (po zmene) | iba zápasy s ≥2 rodinami a čerstvými kurzami; ceiling prefilter zahodí väčšinu trhov |
| overovací prepočet | × počet prepočtov za cyklus (až 3) | |
| Inspector arb worker | lineárne, každý cyklus všetko | 168/814/1 525/2 455 ms pri 8/25/50/100 knihách (offline syntetika) |
| Inspector API | stránkované, merané v ms | |

Rozdeľovanie podľa športu je exaktné (šport je tvrdé veto aj kľúč indexu). 100 kníh, `scale 0.25`, oddelené `resolve` + arbitráž (merané, `/tmp` skript, súčet skupín 12 408 = bez rozdelenia): futbal 69 681 reprezentácií 21,4 + 23,1 s, tenis 14,2 + 8,1 s, hokej 4,6 + 1,7 s, volejbal 2,2 + 2,4 s, basketbal 0,9 + 3,1 s, esport 0,6 + 2,5 s. Najväčší shard (futbal) nesie ~52 % práce – samotný šport nestačí, futbal treba deliť ďalej (napr. podľa dňa začiatku s prekryvom okna párovania; neimplementované). `OFF_SPORTS` už dnes dovoľuje spustiť viac scannerov s rôznymi športmi; každý však sám načíta všetky kurzy a potrebuje vlastný pracovný adresár so stavovými súbormi.

## Kapacitný odhad (odhad, nie meranie)

Predpoklady: priemerne 1 500 PREMATCH zápasov a 150 kurzov na zápas na knihu pri plnej hĺbke (syntetika `scale 0.25` má ~1 200 zápasov a ~42 kurzov), 60 % natívnych a 40 % prehliadačových kníh, 5 stránok na profil Chromia. Engine (merané na syntetike, `f4e0125`): arbitráž `find_split` + `classify` 8–10 µs/kurz, dva overovacie prepočty ďalších ~7 µs/kurz, ~0,9 KiB/kurz v procese scannera. Párovanie interpolované z nameraných bodov 2 k–121 k reprezentácií (8 kníh × 1 500 ≈ syntetických 25 kníh, 100 × 1 500 ≈ 1,25× syntetických 100 kníh, exponent ~1,4).

| Kníh | Natívne zberače | Prehliadače | Scanner PREMATCH (1 proces) | Inspector | Spolu |
|---:|---|---|---|---|---|
| 8 | 3–5 procesov, ~1 GiB, <1 jadro | 1–2 profily, 1,6–3 GB, 0,6–1,1 jadra | ~1,8 M kurzov: arbitráž 14–18 s, s prepočtami ~27–31 s, párovanie ~1 s, ~1,6 GiB | ~2 GiB | 6–8 GiB, 3–4 jadrá |
| 25 | 15, ~4,5 GiB, 1–3 jadrá | 2, 3,1 GB, 1,1 jadra | ~5,6 M kurzov: arbitráž 45–56 s, s prepočtami ~85–95 s, párovanie ~5 s, ~5 GiB – nad `INTERVAL_SEC=60` | ~5 GiB | ~18–20 GiB, 6–8 jadier |
| 50 | 30, ~9 GiB, 2–6 jadier | 4, 6,2 GB, 2,2 jadra | ~11 M kurzov: arbitráž 90–110 s, s prepočtami ~170–190 s, párovanie ~13 s, ~10 GiB – nutný sharding (≥3–4 procesy) | ~10 GiB | ~35–40 GiB, 12–16 jadier |
| 100 | 60, ~18 GiB, 4–12 jadier | 8, 12,4 GB, 4,5 jadra | ~22 M kurzov: arbitráž 180–220 s, s prepočtami ~340–380 s, párovanie ~30–35 s, ~19 GiB – nutný sharding 6–8 procesov a inkrementálna arbitráž | ~20 GiB | ~70–90 GiB, 25–35 jadier, 2–3 stroje |

Nezávislé natívne zberače sú dnes samostatné systemd jednotky (vlastná izolácia zlyhania a odmietnutia prístupu). Zdieľať sa dá Chromium medzi kompatibilnými stránkami a stroj, nie session ani pacer.

## Jeden server vs. viac strojov

- 8 kníh: jeden vyhradený server (8 jadier, 32 GB), jeden scanner. Zdieľaný 4-jadrový Proxmox nestačí ani na 8 (staging: CPU hostiteľa 93 %).
- 25 kníh: stále jeden server (8–12 jadier, 32 GB), ale scanner pri plnej hĺbke prekročí 60 s cyklus → 2 inštancie cez `OFF_SPORTS` (futbal / ostatné) alebo dlhší `INTERVAL_SEC`.
- 50 kníh: jeden 16-jadrový/64 GB server je hraničný; zber treba rozdeliť a scanner shardovať (futbal ďalej podľa dňa – vyžaduje novú voľbu).
- 100 kníh: zber na 2+ strojoch (existujúce `INGEST_REMOTE` + `/changes` kurzory už umožňujú vzdialených producentov), centrálne párovanie/arbitráž shardované podľa športu a dňa, Inspector samostatne. Message broker ani distribuovaná DB nie sú potrebné: kurzorový pull s per-stream aplikáciou (táto vetva) zvládne izoláciu pomalého producenta. Každý shard dnes číta všetky kurzy (prenos/dekódovanie × počet shardov) – pri 100 knihách treba filtrovať streamy podľa športu už pri čítaní.

## Zostávajúce obmedzenia

1. Scanner prepočíta všetky zápasy každý cyklus; žiadna inkrementálna arbitráž. Predpoklad: stabilné identity `Event`/`Quote` z bridge a horizont čerstvosti na zápas.
2. `_hypotheses` posudzuje dvojice surových zápasov rôznych skupín; pri 100 knihách superlineárne. Riešenie na úrovni skupín mení výstup → rozhodnutie o stratégii párovania.
3. Jeden GIL: PREMATCH, LIVE slučka, feedy a diagnostika súperia o jedno jadro.
4. Inspector arb worker prepočíta všetko pre PREMATCH aj LIVE bez zmeny; zabudnuté dráhy nechávajú otvorené SQLite súbory; pre 100 kníh treba spustiť s `--max-books` ≥ 100 (a `--max-streams` podľa počtu kníh na inštanciu).
5. Veľké snímky: dvojitá serializácia v publisheri, serializácia pre každého čitateľa, 64 MiB limit.
6. LIVE párovanie pri 100 knihách (~17–22 s na cyklus pri `LIVE_INTERVAL_SEC=3`): okno ±15 min bez brány predpony obsahuje veľkú časť LIVE ponuky; potrebné inkrementálne párovanie (iba nové/zmenené reprezentácie) alebo LIVE shard podľa športu.
7. Merania sú syntetické; reálnu hustotu pomenovaní a trhov 100 kníh nemáme. Zber a CPU PSI na proxmox2 skúma Sol samostatne.

## Overenie

Offline, lokálne (Apple M4), žiadna požiadavka na stávkovky ani PulseScore:

- `python -m surebet.tests`: Python 3.11.15 aj 3.14.10 „Všetky testy prešli“ (po `c10a9b1`).
- `python -m surebet.engine_tests`: nový test `test_family_pruning_matches_full_search` porovnáva orezávanie s úplným hľadaním (120 zápasov, 16 kníh, hrubá mriežka cien → veľa zhôd); mutácie (iba top-1 rodina) zachytí.
- `surebet/matching_tests.py`: `test_legacy_live_independent_of_hash_seed` (seed 1/6/12) – na `18f69f0` padá (25 vs 24 hypotéz), na vetve prechádza.
- Ekvivalencia párovania voči `18f69f0` (25 kníh, 3 cykly so zmenami): varianty plain, `MATCH_V2`, `MATCH_V2`+`MATCH_TIER3`, `MatchStore`, V2+store, LIVE, LIVE+V2 – rovnaké skupiny, hypotézy, rozhodnutia aj surebety. `scale_bench --compare`: PREMATCH 8/25/50/100 a LIVE 8/25/50/100 `zhoda=True` vo všetkých cykloch.
- Regresné testy pre opravy prenosu, Inspectora a zberu: `surebet.ingestion.tests` (33 scenárov), `ingestion.tests_publish`, `inspector.tests`, `inspector.tests_ingest`, `cdp_gateway.tests`, testy Niké a Stake. Pri chybách z tabuľky nálezov bol pôvodný výsledok zmeraný na `18f69f0` (stĺpec Dôkaz).
- Brány integrácie (`check_integration.py`) pre bet365, doxxbet, fortuna, nike, stake, synottip, tipos, tipsport: všetky exit 0.
- `tools/dashboard_fleet.py --check`: OK (výpadok A stale po 14,7 s, obnova 0,26 s).
- `tools/remote_deployment_bench.py --profile combined --compare`: „rovnaké dáta, stav a výstup scannera“.
- Node `tools/bet365-cdp`: `test.mjs`, `test-plan`, `test-flush`, `test-nike`, `test-stake`, `test-doxx`, `test-fortuna`, `test-chance`, `test-tipos`, `test-tipsport` OK; `test-e2e.mjs` a `test-e2e-tipos.mjs` proti atrape (všetky hostiteľa presmerované na 127.0.0.1, dočasný profil) OK.
- Izolované demo (dočasný adresár, prázdne `TELEGRAM_*`): exit 0, 4 zápasy, 0 surebetov, provizórne skupiny zhodné s `18f69f0`.
- Nespustené: `python -m surebet.tipsport_feed.e2e` – vyžaduje Chrome for Testing, ktorý tu nie je nainštalovaný; `surebet/tipsport_feed` vetva nemení.
