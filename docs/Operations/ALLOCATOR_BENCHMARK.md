# Benchmark alokátorov pamäte (PREMATCH ingestion)

Pre vývojárov a agentov: offline porovnanie nastavení alokátora pri príjme
PREMATCH dát. Päť syntetických zdrojov prechádza cez `vectors.encode`/`decode`,
`OddsStore.apply` a export `changes` s kurzorom čitateľa. Oba prenosy čítajú
riadky priebežne cez štandardný JSON dekodér. HTTP, sieť, produkčné dáta
a zmeny služieb sú mimo merania.

## Spustenie

Z koreňa repozitára. Testy aj meranie spusti v dočasnom adresári:

```bash
(
  set -eu
  repo=$(git rev-parse --show-toplevel)
  root=$(mktemp -d /tmp/sb.XXXXXXXX)
  mkdir "$root/work" "$root/tmp"
  cd "$root/work"
  offline() {
    env -i PATH="$PATH" HOME="$PWD" PYTHONPATH="$repo" TMPDIR="$root/tmp" \
      PHASE_B_LIVE_EXECUTION=0 live_enabled=0 python3 -B "$@"
  }
  offline -m unittest discover -s "$repo/tools/benchmarks" -p test_bench_allocator.py
  offline "$repo/tools/benchmarks/bench_allocator.py" \
    --n-per-book 200 --cycles 30 --warmup-cycles 5 --runs 3 --seed 42 \
    --expiry-cycle 20 --parallel-lanes 4 --json "$root/result.json"
  echo "$root/result.json"
)
```

Po spracovaní výsledku odstráň vytvorený dočasný adresár. Na rýchlu kontrolu
použi `--variants default --n-per-book 12 --cycles 6 --runs 1`. Bez `--json`
alebo s `--json -` ide čistý JSON na stdout a tabuľka na stderr. Pri zápise
do súboru ide tabuľka na stdout. `--worker --variant` je interný režim;
samotný názov variantu nemení už spustený interpreter.

## Varianty

| Variant | Nastavenie | Platnosť |
|---|---|---|
| `default` (A) | bez oboch premenných v čistom prostredí | všade |
| `arena2` (B) | `MALLOC_ARENA_MAX=2` | len Linux/glibc |
| `malloc_arena2` (C) | `PYTHONMALLOC=malloc` + `MALLOC_ARENA_MAX=2` | len Linux/glibc |
| `mimalloc` (D) | `PYTHONMALLOC=mimalloc` | ak interpreter prijme nastavenie |

Každý beh má nový proces. `config.variants_filter` obsahuje výber z `--variants`
alebo `null` pre všetky. Dostupnosť vynechaných variantov (`filtered_out`)
sa netestuje. Na macOS a pri neznámej libc sú vybrané B a C `not_applicable`. `not_supported`
znamená neúspešný štart skúšobného procesu. Pri `applicable` over aj `runs_ok`.

`runtime.requested_env` udáva požiadavku, `env` hodnoty pozorované v procese.
Účinný alokátor ani limit arén tým nemožno dokázať: `effective_allocator`
a `effective_arena_max` zostávajú `null`. `free_threaded_build` opisuje zostavu
CPythonu. Ak je zostava neznáma alebo má voliteľný GIL, `gil_enabled` je `null`.
`--parallel-lanes` je strop. Každý zdroj má vlastný store, generátor, vektorové
bázy a kurzor. `threads_used` počíta rôzne vlákna počas cyklu. Ani viac vlákien
nedokazuje súčasnú prácu na viacerých jadrách.

## Čo sa meria

Číslovanie začína nulou vrátane warmupu. `--expiry-cycle 0` vypína obnovu;
automatická hodnota je 20, ak sa zmestí a zostane aspoň jedna meraná DELTA.
Príklad vyššie dá 35 záznamov: 1 úvodnú snímku, 4 zahrievacie dávky DELTA,
29 meraných dávok DELTA a 1 obnovu. Pri nulovom warmupe zaberie úvodná snímka
prvý cyklus. Obnova počas warmupu neuberie z počtu meraných dávok.

- `initial`: inventár sa vytvorí raz. Úvodný SNAPSHOT používa rovnaké objekty
  ako kontrolný súčet vstupu. Jeho čas nezahŕňa generovanie inventára.
- `measured`: iba DELTA po warmupe. Ak je index deliteľný piatimi a zdroj
  má viac ako 10 zápasov, časť ID sa nahradí novými. V tom istom cykle sa
  menia ceny a potvrdzujú iba zápasy, ktoré zostali z predošlého cyklu.
- `expiry_wall_ms` a `expiry_cpu_ms`: po posune času za `max_age` sa obnoví
  dostupnosť zdroja a potvrdí jeden expirovaný zápas na zdroj. Delta musí vrátiť
  odstránenie aj celý zápas. Potom `drop_source` odstráni zdroj a uvoľnia sa
  inventár aj vektorové bázy.
- `recovery`: `recovery_wall_ms` a `recovery_cpu_ms` zahŕňajú nové dáta aj
  SNAPSHOT. Pôvodný `OddsStore` musí na starý kurzor vrátiť snímku obnoveného zdroja.

`aggregate` počíta p50/p95/p99, priemerný čas cyklu a CPU (`process_time`)
iba za `measured`. Odbery RSS a výpočet kontrolných súčtov sú mimo časovania.
`comparison` uvádza priemery dostupných výsledkov jednotlivých behov.
RSS v MiB sa číta cez `/proc` na Linuxe a `ps` na macOS, pri nedostupnosti je
`null`. Špička zahŕňa celý proces vrátane snímok (`ru_maxrss` a namerané RSS).
`rss_before_drop_mib` je odber po predošlom cykle, `rss_after_drop_mib` po
odstránení pred doplnením a `rss_recovery_mib` po obnove.

## Ako čítať výsledok

`parity` kontroluje množiny ID a zhodu SHA-256 v každom cykle vrátane
simulovaných časov potvrdenia, cien a stavov. Jeden beh overí integritu,
opakované behy aj reprodukovateľnosť. `cross_variant` potvrdzuje zhodu
výsledkov rôznych nastavení. `cross_allocator` zostáva `false`, keďže rozdiel
aktívnych alokátorov nemožno doložiť. Pred porovnaním výkonu skontroluj
zostavu Pythonu, GIL, počet vlákien, veľkosť záťaže a rozptyl viacerých behov.
Okamžitý odber RSS pri syntetickej záťaži nedokazuje trvalú úsporu v produkcii.

Návratový kód `0` znamená úspech, `1` neplatné hodnoty, nedostupný výber
alebo chybu zápisu. `2` označuje chybnú syntax CLI alebo zlyhanie kontroly
(`parity.gate_errors`): chybný výstup, chýbajúci beh, nesúlad ID či kontrolných
súčtov. Pri zlyhaní workera sa uvádza návratový kód a bezpečný názov chyby
s fázou, ak ho worker poskytol. Surový výstup výnimky sa neukladá.
