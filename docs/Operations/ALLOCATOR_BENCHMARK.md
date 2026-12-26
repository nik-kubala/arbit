# Benchmark alokátorov pamäte (PREMATCH ingestion)

Offline porovnanie variantov alokátora pamäte pre cestu PREMATCH ingestion
(`vectors.encode`/`decode` → `OddsStore.apply`/`changes`). Bez siete, SSH,
produkčných dát a zmien produkčných predvolieb.

## Spustenie

```bash
repo=$(git rev-parse --show-toplevel)
root=$(mktemp -d /tmp/sb.XXXXXXXX)
mkdir "$root/work" "$root/tmp"
cd "$root/work"
env -i PATH="$PATH" HOME="$PWD" PYTHONPATH="$repo" TMPDIR="$root/tmp" \
  PHASE_B_LIVE_EXECUTION=0 \
  python3 -B "$repo/tools/benchmarks/bench_allocator.py" \
  --n-per-book 200 --cycles 30 --warmup-cycles 5 --runs 3 --seed 42 \
  --expiry-cycle 20 --parallel-lanes 4 --json "$root/result.json"
```

Testy:

```bash
repo=$(git rev-parse --show-toplevel)
root=$(mktemp -d /tmp/sb.XXXXXXXX)
mkdir "$root/work" "$root/tmp"
cd "$root/work"
env -i PATH="$PATH" HOME="$PWD" PYTHONPATH="$repo" TMPDIR="$root/tmp" \
  python3 -B -m unittest discover \
  -s "$repo/tools/benchmarks" -p "test_bench_allocator.py" -v
```

## Varianty

| Variant | Nastavenie | Platnosť |
|---|---|---|
| `default` (A) | bez zmien | všade |
| `arena2` (B) | `MALLOC_ARENA_MAX=2` | len Linux/glibc |
| `malloc_arena2` (C) | `PYTHONMALLOC=malloc` + `MALLOC_ARENA_MAX=2` | len Linux/glibc |
| `mimalloc` (D) | `PYTHONMALLOC=mimalloc` | len ak build prijme env |

Benchmark nikdy neoznačí nepodporovaný variant ako otestovaný. Na Darwin
(libSystem) sú B a C `not_applicable`. Pri neznámom libc sú glibc varianty
`not_applicable` (fail closed). Build podpora mimalloc neznamená, že je
predvolený – variant D sa spustí vždy, keď je env prijatý.

## Čo sa meria

- **RSS working set**: `/proc/self/statm` (Linux) alebo `ps` (Darwin);
  `null` ak zdroj nie je dostupný
- **RSS peak**: `max(working, ru_maxrss)` – kernel counter `ru_maxrss` je
  dávkovaný a môže zaostávať za working RSS
- **RSS after drop**: okamžitý odber po vyčistení inventára/zdrojov/bases,
  pred doplnením (len expiry cyklus); nie je zárukou produkčných úspor
- **CPU**: `process_time()` per cyklus
- **Wall čas**: p50 / p95 / p99 / mean (len merané cykly)
- **Korektnosť**: streaming SHA-256 per fixture; zahŕňa simulované
  `confirmed_at`/`observed_at`, identity, ceny, statusy; bez wall-clock časov

## Pracovná záťaž

Deterministická syntetická inventúra so syntetickými ID (`book-a` až `book-e`):

- Warmup SNAPSHOT → staggered refresh DELTA (mutácia cien + heartbeat)
- Churn každých 5 cyklov: drop cez `Batch.removed` → mutácia len preživších
  (nové ID vylúčené zo changed/confirmed loop) → additions v `Batch.fixtures`
- Expiry (`--expiry-cycle N`): sim clock past `max_age` → `drop_source` →
  fresh SNAPSHOT
- Parallel lanes (`--parallel-lanes N`): ThreadPoolExecutor, deterministické
  poradie výsledkov
- Inventory assert: porovnanie množín ID (nie len počtov) pri každom cykle

## Correctness gate

Benchmark zlyhá (rc=2) pri: worker chybe, malformed výstupe, 0 behoch,
inventory mismatch v ľubovoľnom cykle, checksum mismatch v ľubovoľnom cykle.
Single-variant beh netvrdí cross-allocator paritu.

## Rozhodovacie kritériá

1. **Korektnosť nadovšetko** – identické checksumy v každom cykle naprieč
   variantmi; rozdiel = blokujúca chyba
2. **RSS working vs peak** – nižší peak pri rovnakom working set je lepší
3. **p95/p99 wall** – predvídateľnosť dôležitejšia než priemer
4. **Parallel lanes** – na glibc otestuj `--parallel-lanes 4+` pre arény
5. **Opakovateľnosť** – aspoň 3 behy; rozptyl p95 > 20 % = šum merania

## Výstup

- **JSON** (`--json <path>`): `probes`, `results`, `parity` (s `gate_errors`),
  `comparison`
- **stdout**: tabuľka + PARITY verdict
- **rc**: 0 = OK, 2 = parity FAIL, 1 = neplatné argumenty / žiadny variant

## Limitácie

- Syntetická záťaž slúži na relatívne porovnanie, nie kapacitné plánovanie
- Na Darwin nie je možné otestovať glibc varianty (B, C) – vyžaduje Linux VM
- RSS z `/proc` zahŕňa celý proces, rozlíšenie ~1 MiB
- `rss_after_drop_mib` je okamžitý odber pred doplnením; nepreukazuje
  produkčné úspory pamäte
