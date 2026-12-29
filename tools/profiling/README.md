# Profilovanie Gateway, Scannera, Inspectora a CPU služby Fortuna

**Publikum:** operátor a agenti. S2 číta iba súhrny z `index.json` v1. Nástroj
nespúšťa služby, nevyhľadáva procesy a nemení konfiguráciu. Python 3.11+,
POSIX, lokálny súborový systém s `flock`. Na replay treba aj `requirements.txt`.

## Offline

Z koreňa checkoutu, bez prevádzkového stavu:

```bash
set -eu
repo=$PWD
root=$(mktemp -d)
root=$(cd "$root" && pwd -P)
mkdir -m 700 "$root/work" "$root/tmp" "$root/profiles"
export OUT="$root/profiles"
cd "$root/work"
profile() {
  env -i PATH="$PATH" HOME="$PWD" TMPDIR="$root/tmp" PYTHONPATH="$repo" \
    PHASE_B_LIVE_EXECUTION=0 PYTHONHASHSEED=0 nice -n 12 python3 -B -m tools.profiling "$@"
}
profile capabilities
profile replay --service scanner --kind baseline --events 400 --cycles 8
profile replay --service scanner --kind cpu --events 400 --cycles 8 --output "$OUT"
profile replay --service inspector --kind ram --events 100 --cycles 2 --output "$OUT"
profile replay --service gateway --kind disk --events 400 --cycles 4 --output "$OUT"
profile replay --service gateway --kind network --events 400 --cycles 4 --output "$OUT"
env -i PATH="$PATH" HOME="$PWD" TMPDIR="$root/tmp" PYTHONPATH="$repo" PHASE_B_LIVE_EXECUTION=0 \
  python3 -B -m unittest tools.profiling.test_profiles tools.profiling.test_cli tools.profiling.test_imports
```

Jeden beh naraz. `--events` 10–400 (RAM do 120), `--cycles` 1–8.
Pri nedostatku kapacity zastaviť. [Merania a rozsah replayu](RESULTS.md).
`baseline` meria rovnaký výpočet ako CPU bez vzorkovania. Výstup JSON obsahuje
procesorový a nástenný čas slučky v ms, RSS po každom cykle z Linux `statm`
(inak `null`), maximum procesu z `getrusage` vrátane prípravy a spracovania
profilu. Metódy OS sa môžu mierne líšiť. `results` je veľkosť posledného
exportu v bajtoch, počet potvrdených skupín Scannera alebo udalostí Inspectora.

| Druh | Pôvod a význam šírky |
|---|---|
| CPU | `ITIMER_PROF` 25 Hz v jednovláknovom replayi, počet doručených vzoriek Python zásobníka. Dlhé C volania oneskorujú signály. Obsadený časovač alebo prázdny profil spôsobí chybu. |
| RAM | `tracemalloc`, živé bajty alokované počas okna, najviac 6 rámcov, snímka na konci. Zahŕňa držaný výsledok. Nezahŕňa všetku natívnu pamäť. Trasovanie je drahé, merať oddelene. Memray používa okamih maxima. |
| Disk | `capture.IO.read/write`: počty a skutočne prečítané/zapísané bajty binárneho súboru vrátane page cache. Počet volaní API, fyzické IOPS neznáme. |
| Sieť | `capture.IO.wait_readable`: monotónne ns v `select` vrátane plánovania a timeoutov. Prenesené bajty osobitne, bez odhadu RTT. |

`capture.cpu()` a `capture.ram()` sú kontexty pre vlastný izolovaný Python
replay. `IO()` meria len explicitne obalené volania. Po okne zavolať
`io.disk.stop()` / `io.network.stop()` a `report.publish(out, service, profile, offline=True)`.
Príkaz `profile replay` podporuje pre disk a sieť iba `--service gateway`: prenáša syntetický
export cez dočasný súbor a lokálny `socketpair` bez externého spojenia.
Pre Scanner a Inspector tento príkaz odmietne oba druhy. Oddeliť adresáre
pre replay a prevádzku. Nikdy nezamieňať tieto prenosy za telemetriu služby.

### Scanner a Inspector: syntetické I/O

Z rovnakého izolovaného `work`, s vlastným prázdnym `$OUT` (0700 mimo Git).
Použite absolútnu cestu bez symlinkov vrátane rodičov (`pwd -P`; napr. `/var`
na macOS býva symlink).
Oba režimy vyžadujú samostatný `$root/tmp` na disku (voľných aspoň 9 GiB + 100 MiB).
Táto dvojica replayov vyžaduje neprivilegovaný Linux, `bwrap`, používateľské,
PID a sieťové menné priestory, súkromný `/proc` a `pidfd_open`. Pri chýbajúcej
izolácii sa beh zastaví. Nastavte `$CORE` na jedno voľné jadro.
Spúšťajte po jednom: `scanner` alebo `inspector`, `network` alebo `disk`,
10–200 udalostí, 1–8 cyklov.

```bash
env -i PATH="$PATH" HOME="$PWD" TMPDIR="$root/tmp" PYTHONPATH="$repo" \
  PHASE_B_LIVE_EXECUTION=0 PYTHONHASHSEED=0 taskset -c "$CORE" nice -n 17 \
  python3 -B -m tools.profiling.service_io --service scanner --kind network \
  --events 40 --cycles 2 --output "$OUT"
```

- **Sieť:** pred meraním vznikne snímka a delty cez `OddsStore.changes` a `vectors.encode`.
  Lokálny `wire.serve` vracia pripravené HTTP odpovede. `RemoteAdapter._batch`
  a `Hub._pull_locked` volajú `read_changes`. Šírka je čas klienta v pridanom
  `select` pred čítaním (ns) vrátane plánovania a obsluhy požiadavky na serveri.
  Nedá sa z neho odvodiť čistý čas prenosu, RTT ani CPU. `wait_samples` počíta
  vzorky čakania s overenou cestou `wait_path`; jedno volanie `read_changes`
  môže potrebovať viac čítaní `recv_into`.
  JSON rozlišuje celé prijaté bajty, telo, CPU dekódovania
  mimo obalených čítaní a čas spracovania v Inspectore. Oba behy kontrolujú
  všetky bajty vrátane hlavičiek aj celú dekódovanú dávku pri pevnom čase a epoche.
- **Disk:** `strace -T -C -U calls,name` sleduje iba vlastný nový proces a jeho dočasné súbory.
  Značky volaní oddeľujú `_state_write` a `_write_json_atomic` od `History.flush`
  a `ArbHistory.write`. Šírka udáva logické bajty vrátane page cache. `paths` obsahuje
  počty a časy syscallov vrátane samostatnej synchronizácie a premenovania.
  Kontroluje sa záverečný súčet volaní. Inspector podporuje len postupné pridávanie
  celých rámcov WAL: pre každý zápis porovnáva súbor, offset a veľkosť s rastom WAL
  v danom cykle. `ArbHistory` vyžaduje aj záverečnú synchronizáciu. Iný priebeh
  (napr. checkpoint) odmietne. Trasovanie spomaľuje zápisy; fyzické IOPS zostávajú neznáme.

Každý beh má vlastný PID priestor a iba loopback. Pri prerušení, limite 60 s alebo
prekročení 2 MiB na ktoromkoľvek výstupe ukončenie PID 1 odstráni aj oddelených potomkov.
`baseline` a `measured` merajú čas volaní; `duration_s` zahŕňa aj kontrolu dát.
Pri zhode kontrolných súčtov a pôvodu operácií vznikne pár SVG/HTML a položka
`offline-` vo v1 pre S2. Testy `tools.profiling.test_service_io` štandardne
používajú náhrady; `PROFILE_IO_INTEGRATION=1` zapne aj lokálne prenosy a zápisy.

## Len pre povereného operátora

Po samostatnom schválení, pri dostatočnej rezerve a bez aktívneho STOP:
overiť revíziu, službu (`gateway`, `scanner`, `inspector`, pri CPU aj `fortuna`), jej aktuálny PID
a existujúce oprávnenia. Použiť dôveryhodné nástroje v PATH, vyhradený prázdny
absolútny `$OUT` režimu 0700 mimo Git, bez symlinkov, vo vlastníctve operátora.
`capabilities` udáva prítomnosť binárky/modulu; prístup k procesu overuje OS.
Bez pridávania oprávnení, reštartu, zníženia ochrany alebo opakovania po zamietnutí.

`--service fortuna` patrí výlučne procesu `surebet-server-fortuna.service`
(`surebet.ingestion serve`). Použiť len s `capture-cpu` alebo `import-cpu`.
Službu určuje operátor; nástroj nevie overiť väzbu PID na jednotku. `replay`
a `import-ram` túto voľbu odmietnu. V Obsidiane má profil vlastný názov služby.

```bash
# V overenom checkoute; bez xtrace, py-spy 0.4.4 cez absolútnu cestu v PATH
set -eu
umask 077
python3 -B -m tools.profiling capabilities
python3 -B -m tools.profiling capture-cpu --pid "$PID" --duration 4 \
  --service "$SERVICE" --output "$OUT"
```

`capture-cpu` používa py-spy `--nonblocking` s požadovanou frekvenciou 20 Hz.
Vzorkuje aktívne vlákna. Nízky počet vzoriek sám osebe nerozlíši nečinnosť
od nedostatku času CPU pre vzorkovač. Skutočnú frekvenciu z neho nemožno určiť.

`--duration` určuje **minimum 1–14 celých sekúnd** (predvolene 10). Pre schválený
zber v prevádzke odporúčame minimum **4 s** overené na syntetickom procese.
Py-spy môže vrátiť dáta skôr, preto dostane sekundu navyše (`-d 5` pri 4 s).
Celý beh vrátane štartu a ukončenia má limit `min(minimum + 5 s, 15 s)`.
Pri minime 14 s vyčerpá `-d 15` celý limit bez rezervy na štart a ukončenie;
aj riadny zber preto môže skončiť bez výsledku. Vyššie minimum sa odmietne pred štartom.

`duration_s` je skutočne namerané okno od prijatia hlavičky po prvé neprázdne
dáta. Py-spy neuvádza čas každej vzorky; rezerva nezaručuje úspech. Čakanie
na záverečné hlásenie ani ukončenie procesu okno nepredĺži. Výstup sa spracuje
v pamäti. Vyžaduje sa dosiahnutie minima, úspešný koniec, prázdny stderr
a zhoda počtu vzoriek so záverečným hlásením bez chýb. Pri krátkom okne,
strate, varovaní alebo neznámom formáte sa nič nepublikuje. Pri chýbajúcom
nástroji ostáva offline replay.

`import-cpu` je len pre **už dokončené a overené** záznamy. Vstupom sú čisté
zbalené zásobníky bez diagnostiky. Živý proces doň nepripájať cez rúru:
stdin neposkytuje stav producenta. Importovať len dôveryhodné súkromné
záznamy mimo Git a mimo adresára pre S2:

```bash
python3 -B -m tools.profiling import-ram --input "$MEMRAY_FILE" --service "$SERVICE" --output "$OUT"
python3 -B -m tools.profiling import-cpu --source perf --duration "$SECONDS_CAPTURED" \
  --captured-at "$START_UTC" --service "$SERVICE" --output "$OUT" < "$FOLDED"
```

Memray: absolútna cesta bez `..` a symlinkov, samostatný adresár 0700,
súbor 0600 s jediným odkazom do 256 MiB, oba vo vlastníctve operátora.
`FileReader` číta cez otvorený deskriptor (`/proc/self/fd` alebo `/dev/fd`);
výsledok zahŕňa iba alokácie s Python zásobníkom v maxime.
Perf: iba **počty CPU vzoriek** zo `stackcollapse-perf.pl`
(jeden event, bez váženia periódou), formát `root;leaf 12`. Nikdy nepripísať
cykly, bajty či ns vzorkám. Pre staršie záznamy uviesť začiatok v UTC a reálne
trvanie; bez `--captured-at` sa použije začiatok importu stdin. Disk/sieť nemajú
režim pripojenia k bežiacemu PID. Chýbajúce meranie ostáva neznáme.

## Výstup pre S2

UTF-8 `{"version":1,"profiles":[...]}`, najnovší zápis prvý. Položka:
`id`, `service`, `kind`, `captured_at` (ISO UTC), `duration_s`, `unit`
(`samples`, `bytes`, `ns`), `hotspots` (do 10 dvojíc `label`, `value`),
`svg` a `html` (`<id>.<prípona>`). ID je `[a-zA-Z0-9_-]{1,64}`, replay má
prefix `offline-`. Hotspot sčíta váhu listov s rovnakým názvom; pri I/O ju
pripíše známemu volajúcemu. V grafe zostáva aj samotná operácia. Šírka rámca
zahŕňa potomkov. Korene sú dole, os X vyjadruje podiel. Popis a
presná hodnota sú v titulku po prejdení myšou. Rámce pod 1 px sú skryté.

Názvy mimo pevného zoznamu sa pred sčítaním zmenia na `other`. Staré agregáty
sa spätne rozlíšiť nedajú. Py-spy 0.4.4 môže uviesť aj triedu; iba presné
zhody zo zoznamu v `capture.py` sa zlúčia s krátkym názvom metódy
(napr. `JSONEncoder.iterencode` → `iterencode`). Cesty sa zahodia.
S2 kontroluje názvy z indexu aj SVG nezávisle od producenta.

Podklad pre 21 názvov funkcií a 15 presných názvov metód: offline
`cProfile` na `a09a1afe`, Python 3.13.5.
Gateway s testovacím zdrojom a kontrolou čerstvosti spracoval 300 syntetických
udalostí (`ingest`, `pump`, `plan`, `changes`, `vectors.encode`, `decode_changes`).
Fortuna cez `parse_markets` a `prematch_adapter` s `FakeEngine` spracovala
prvý PREMATCH detail z `DETAIL_FILES` (1 706 trhov, 2 796 výsledkov).
Pri exporte cez `vectors.encode` sa `_fixture_line` / `_market_rows` volali
300 / 300-krát v Gateway a 1 / 27-krát vo Fortune. Sú to počty volaní
v offline scenári, bez odhadu podielu CPU v prevádzke.

Maximálne 24 koncových rámcov, 4 096 rôznych zásobníkov, vstup 8 MiB /
riadok 16 KiB. Súbory 0600,
index sa vymieňa atomicky po dokončení oboch statických grafov. Rotovať
vyhradený adresár pred 1 MiB indexu; nástroj staré profily nemaže.
S2 má overiť schému, vlastníctvo a cesty pri čítaní, zobrazovať len textové
hodnoty a grafy ponúknuť samostatne. Nevkladať obsah súborov cez `innerHTML`.
