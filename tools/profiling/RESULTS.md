# Offline meranie · 27. 12. 2026

Základ služieb `aadd8eda`, proxmox-main, Linux, CPython 3.13.5. [Postup](README.md),
seed 42, `PYTHONHASHSEED=0`, čistý dočasný cwd, samostatné procesy, postupne
na jednom jadre, nice 12, limit adresného priestoru 1,5 GiB/proces.
**11 behov, všetky rc 0** (3 základné, 3 CPU, 3 RAM, 2 prenosy).
Na 4 jadrách bol pri štarte behov `load1` 4,2–6,1; súbežná práca skresľuje
časy. Jeden pár behov nestačí na určenie réžie ani na schválenie optimalizácie.

## Rovnaká vstupná snímka

`bench_inspector.generate_workload`: 400 udalostí, 2 126 reprezentácií,
129 310 kurzov, 8 cyklov. Vstup a naplnenie `OddsStore` vznikajú pred meraním.
Časy sú za celú slučku. RSS je koniec posledného cyklu v základnom behu.

| Služba a meraný úsek | CPU ms bez / so zberom | Wall ms bez / so zberom | RSS B | Vzorky |
|---|---:|---:|---:|---:|
| Gateway: `changes` → `iter_json`, spojenie exportu do bajtov | 4 537,168 / 4 502,937 | 5 811,900 / 4 789,560 | 214 319 104 | 113 |
| Scanner: `scale_bench.cycle` nad exportom bridge, vrátane kontrolných súčtov | 2 053,129 / 2 131,205 | 2 066,188 / 2 882,805 | 176 668 672 | 49 |
| Inspector: `resolve.resolve` → `resolve.export` po zdrojoch | 5 456,513 / 5 434,363 | 7 328,650 / 9 197,897 | 206 225 408 | 112 |

Gateway mal v oboch behoch rovnaký SHA-256 posledného exportu po normalizácii
náhodnej epochy. Scanner mal 467 potvrdených skupín a zhodný `full_sha` posledného
cyklu. Inspector mal v oboch 2 124 udalostí; kontroloval sa počet. Úplná parita
všetkých výstupov cez všetky cykly ostáva podmienkou budúcej optimalizácie.

## Kandidáti podľa CPU základného behu

1. **Inspector, tvorba udalostí a kurzov.** V zásobníku `_event` bolo 106/112
   vzoriek, z toho 45 aj v `_static`. Na konci menšieho RAM behu pripadlo na
   `bridge.py:686` (`Quote` a zoznamy) 6 209 752 B, na `:685` (trace) 2 058 886 B
   a `:668` (slovníky) 1 054 736 B z 10 556 727 B. Ide aj o stále držaný výstup.
   Ďalšie meranie: skutočná miera opakovaného použitia exportu pri čiastkových zmenách.
2. **Gateway, serializácia.** `iterencode` 77/113 listov, `_market_out` 18/113.
   V RAM behu zaberá samotný spojený výsledok replayu 7 910 967 z 7 948 875 B.
   Najprv porovnať s reálnym spôsobom streamovania služby.
3. **Scanner, párovanie.** `resolve` v 47/49 zásobníkoch. Zostavenie kandidátov
   cez prefixový index `matcher.py:1657` a `:2142` má spolu 13/49 listov.
   V RAM behu pripadlo na `matcher.py:812` 203 256 B a `:1457` 75 623 B
   z 960 725 B. Overiť rast a vytesňovanie cache pri obmene vstupov.

RAM: samostatný `tracemalloc`, 100 udalostí, 523 reprezentácií, 30 897 kurzov,
2 cykly. RSS posledných dvoch cyklov v základných behoch bolo pri každej
službe zhodné. **Trvalý únik sa tým nepotvrdil ani nevylúčil.** Chýba dlhý
beh s obmenou dát, pokojová fáza, natívne alokácie a meranie bežiacej služby.

## Prenos rovnakého exportu

4 × 32 972 193 B, každý výsledok porovnaný bajt po bajte so vstupom.
SHA-256 posledného prenosu súhlasí aj so základným exportom Gateway.

| Prenos | Rozsah | CPU ms | Wall ms |
|---|---|---:|---:|
| Dočasný súbor | 8 operácií, 131 888 772 B zápis + rovnaké čítanie | 137,486 | 162,835 |
| Lokálny socketpair | 131 888 772 B prijatých, 5 681 591 ns v `select` | 167,614 | 191,203 |

Fyzické IOPS, externá sieť, história SQLite, celá prevádzka a pokojová spotreba
neboli merané. Všetky grafy používajú len zásobníky z príslušného merania.
Overené aj samostatne: py-spy 0.4.4 nad syntetickým potomkom, Memray 1.21.0
nad lokálnou alokáciou. Perf nebol nainštalovaný; otestovaný je import
zbalených zásobníkov.
