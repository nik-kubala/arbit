# Benchmark alokátorov pamäte (PREMATCH ingestion)

Offline porovnanie variantov alokátora pamäte pre cestu PREMATCH ingestion
(`vectors.encode`/`decode` → `OddsStore.apply`/`changes`). Bez siete, SSH,
produkčných dát a zmien produkčných predvolieb.

## Spustenie

```bash
# Zo koreňa repozitára, z dočasného adresára:
cd "$(mktemp -d)"
PYTHONPATH=<repo> python3 -B <repo>/tools/benchmarks/bench_allocator.py \
  --n-per-book 200 --cycles 30 --warmup-cycles 5 --runs 3 --seed 42 \
  --json /tmp/allocator-result.json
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
| `mimalloc` (D) | `PYTHONMALLOC=mimalloc` | len ak build podporuje a líši sa od default |

Benchmark **nikdy neoznačí nepodporovaný variant ako otestovaný**:
- Na Darwin (libSystem, nie glibc) sú B a C `not_applicable` – `MALLOC_ARENA_MAX`
  je glibc-shpecifické a na Darwin sa potichu ignoruje.
- Ak Python build neprijme `PYTHONMALLOC=mimalloc`, variant je `not_supported`.
- Ak je mimalloc už predvolený alokátor buildu (python.org macOS 3.13+),
  variant D je `same_as_default` – explicitné nastavenie je no-op.

## Čo sa meria

- **RSS**: aktuálna a peak hodnota v MiB po každom cykle (`rss_series`, `rss_peak_mib`)
- **CPU**: `process_time()` per cyklus, priemer a celkový súčet
- **Wall čas**: p50 / p95 / p99 / mean per cyklus (len merané cykly, nie warmup)
- **Korektnosť**: SHA-256 checksum kanonického stavu store po každom cykle
  a na konci; zahŕňa identitu fixture/market/selection, ceny, statusy,
  štrukturálne príznaky freshness (`has_confirmed_at`, `offered`);
  **neobsahuje** wall-clock timestampy (`observed_at`, `confirmed_at`)

## Pracovná záťaž

Deterministická syntetická PREMATCH inventúra (seeded RNG):
- 5 bookmakerov (FortunaSK, NikeSK, Tipos, Synottip, Stake)
- Fixný počet fixture na bookmakera; každá má 8–20 trhov s realistickými
  typmi (1X2, double chance, totals, handicap, BTTS, DNB)
- Fázy: warmup snapshot → staggered refresh deltas (mutácia cien + heartbeat
  potvrdenia) → churn (pridanie/odstránenie ~2 % fixture každých 5 cyklov)
  → expiry/drop simulácia
- Každý cyklus: `vectors.encode` (producent) → `vectors.decode` (čitateľ) →
  `OddsStore.apply` → `OddsStore.changes` → ďalší encode/decode round-trip

## Rozhodovacie kritériá pre výber variantu

1. **Korektnosť nadovšetko**: všetky varianty musia mať identický
   `final_combined` checksum. Ak sa líšia, je to blokujúca chyba –
   alokátor nesmie meniť výsledky výpočtov.
2. **RSS peak vs. RSS current**: ak variant znižuje peak RSS bez významného
   nárastu p95 wall času, je kandidátom na nasadenie. Sleduj najmä
   `rss_peak_mib` a rast `rss_series` v čase (únik pamäte).
3. **p95 wall čas**: pri PREMATCH ingestion je dôležitá predvídateľnosť
   (p95/p99), nie priemerný čas. Variant s nižším p95 pri rovnakom RSS
   je lepší.
4. **CPU total**: pri rovnakom wall čase nižší CPU znamená menej práce
   alokátora – relevantné pri súbežnom zaťažení.
5. **Platforma**: na Darwin nemá zmysel testovať glibc varianty;
   na Linux/glibc je `MALLOC_ARENA_MAX=2` zmysluplný pri viacvláknovom
   zaťažení (znižuje fragmentáciu arén).
6. **Opakovateľnosť**: spusti aspoň 3 behy per variant; porovnaj priemery,
   nie jednotlivé behy. Rozptyl p95 medzi behmi > 20 % znamená šum
   merania, nie reálny rozdiel.

## Výstup

- **JSON** (`--json <path>`): strojovo čitateľný súhrn – `probes`,
  `results` (per-variant per-run dáta), `parity`, `comparison`
- **stdout**: ľudsky čitateľná tabuľka + PARITY verdict
- **Návratový kód**: 0 = parity OK, 2 = parity FAIL, 1 = žiadny spustiteľný variant

## Limitácie

- Syntetická záťaž nereprezentuje presné produkčné rozloženie trhov/cién;
  slúži na relatívne porovnanie alokátorov, nie na absolutne kapasitné plánovanie.
- RSS meranie cez `ps` má rozlíšenie ~1 MiB a zahŕňa celý proces, nielen Python heap.
- Na Darwin nie je možné otestovať glibc-špecifické varianty (B, C);
  vyžaduje samostatné vyhodnotenie na Linux/glibc hostiteľovi.
- `same_as_default` detekcia mimalloc je heuristika založená na build flags;
  na neštandardných buildoch môže byť nepresná.
