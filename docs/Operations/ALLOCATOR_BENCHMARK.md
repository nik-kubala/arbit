# Benchmark alokátorov pamäte (PREMATCH ingestion)

Offline porovnanie variantov alokátora pamäte pre cestu PREMATCH ingestion
(`vectors.encode`/`decode` → `OddsStore.apply`/`changes`). Bez siete, SSH,
produkčných dát a zmien produkčných predvolieb.

## Spustenie

```bash
cd "$(mktemp -d)"
PYTHONPATH=<repo> python3 -B <repo>/tools/benchmarks/bench_allocator.py \
  --n-per-book 200 --cycles 30 --warmup-cycles 5 --runs 3 --seed 42 \
  --expiry-cycle 20 --parallel-lanes 4 --json /tmp/allocator-result.json
```

Testy:

```bash
cd "$(mktemp -d)"
PYTHONPATH=<repo> python3 -B -m unittest discover \
  -s <repo>/tools/benchmarks -p "test_bench_allocator.py" -v
```

## Varianty

| Variant | Nastavenie | Platnosť |
|---|---|---|
| `default` (A) | bez zmien | všade |
| `arena2` (B) | `MALLOC_ARENA_MAX=2` | len Linux/glibc |
| `malloc_arena2` (C) | `PYTHONMALLOC=malloc` + `MALLOC_ARENA_MAX=2` | len Linux/glibc |
| `mimalloc` (D) | `PYTHONMALLOC=mimalloc` | len ak build prijme env |

Benchmark nikdy neoznačí nepodporovaný variant ako otestovaný:
- Na Darwin (libSystem) sú B a C `not_applicable` – `MALLOC_ARENA_MAX` je
  glibc-špecifické.
- Ak libc nie je možné detekovať, glibc varianty sú `not_applicable`
  (fail closed).
- Ak build neprijme `PYTHONMALLOC=mimalloc`, variant D je `not_supported`.
- Build podpora mimalloc **neznamená**, že je predvolený – variant D sa
  spustí vždy, keď je env prijatý.

## Čo sa meria

- **RSS working set**: aktuálna hodnota z `/proc/self/statm` (Linux) alebo
  `ps` (Darwin); `null` ak zdroj nie je dostupný (nikdy 0 alebo -1)
- **RSS peak**: `max(working, ru_maxrss)` – kernel counter `ru_maxrss` je
  dávkovaný a môže zaostávať za aktuálnym working RSS, preto peak nikdy
  neklesne pod working. `null` ak žiadny zdroj nie je dostupný.
- **RSS after drop**: `rss_after_drop_mib` sampled po vyčistení inventára,
  zdrojov a vector bases, ale pred repopuláciou (len pri expiry cykle)
- **CPU**: `process_time()` per cyklus
- **Wall čas**: p50 / p95 / p99 / mean (len merané cykly)
- **Korektnosť**: streaming SHA-256 per fixture; zahŕňa simulované
  `confirmed_at`/`observed_at` (deterministický sim clock), identity, ceny,
  statusy; **neobsahuje** wall-clock timestampy

## Pracovná záťaž

Deterministická syntetická inventúra so syntetickými ID bookmakerov
(`book-a` až `book-e`, nie reálne názvy):

- Fixný počet fixture na book; 8–20 trhov každá (1X2, DC, totals, AH, BTTS, DNB)
- **Warmup**: initial SNAPSHOT
- **Staggered refresh**: DELTA s mutáciou cien + heartbeat potvrdenia
- **Churn** (každých 5 cyklov): drop old subset cez `Batch.removed` → mutácia
  len preživších (novo pridané ID sú vylúčené zo changed/confirmed loop
  v danom cykle) → pridanie nových s deterministickými unikátnymi ID
  (`churn:{book}:{cycle}:{index}`) → additions sú v `Batch.fixtures`
- **Inventory assert**: porovnanie množín ID (nie len počtov) medzi store
  a očakávaným stavom pri každom cykle
- **Expiry** (`--expiry-cycle N`): sim clock skočí past `max_age` →
  `drop_source` → vyčistenie vector bases → fresh SNAPSHOT
- **Parallel lanes** (`--parallel-lanes N`): nezávislé store lanes v
  ThreadPoolExecutor; deterministické poradie výsledkov
- Každý cyklus: assert skutočného inventára store voči očakávanému

## Correctness gate

Benchmark zlyhá (rc=2) ak:
- Ľubovoľný worker skončí chybou alebo malformed výstupom
- Variant má 0 úspešných behov
- Ľubovoľný cyklus má inventory mismatch
- Checksumy sa líšia v **ľubovoľnom** cykle naprieč behmi/variantmi
- Single-variant beh **netvrdí** cross-allocator paritu (len repeatability)

## Rozhodovacie kritériá pre výber variantu

1. **Korektnosť nadovšetko**: všetky varianty musia mať identické checksumy
   v každom cykle. Rozdiel = blokujúca chyba.
2. **RSS working set vs peak**: sleduj `rss_working_final_mib` (ustálený stav)
   aj `rss_peak_mib` (high-water mark). Variant s nižším peak pri rovnakom
   working set je lepší.
3. **p95/p99 wall čas**: pri PREMATCH je dôležitá predvídateľnosť, nie priemer.
4. **Parallel lanes**: na glibc otestuj `--parallel-lanes 4+` – `MALLOC_ARENA_MAX=2`
   má zmysel práve pri viacvláknovom zaťažení.
5. **Opakovateľnosť**: aspoň 3 behy per variant; rozptyl p95 > 20 % medzi
   behmi znamená šum merania.

## Výstup

- **JSON** (`--json <path>`): `probes`, `results`, `parity` (s `gate_errors`),
  `comparison`
- **stdout**: tabuľka + PARITY verdict s rozsahom (cross-allocator / single-variant)
- **rc**: 0 = OK, 2 = parity FAIL, 1 = žiadny spustiteľný variant

## Limitácie

- Syntetická záťaž slúži na relatívne porovnanie, nie kapacitné plánovanie.
- Na Darwin nie je možné otestovať glibc varianty (B, C) – vyžaduje Linux VM.
- RSS z `/proc` má rozlíšenie ~1 MiB a zahŕňa celý proces.
- Parallel lanes používajú GIL; skutočný parallelism je len pri I/O alebo
  C-extensiách. Pre glibc arény je relevantné najmä vláknové správanie
  alokátora, nie CPU parallelism Python kódu.
