# Offline retest na Debian Linuxe

26. 11. 2026, `proxmox-surebet`, Debian 13.7 x86_64, systemd 257, Python 3.13.5 z existujúceho venv. Nasadený zdroj: `2fc840cdd51511f8413ad4c0fc1bcb0956ede3fd` v `/opt/surebet-server/offline-optimization`. Produkčný symlink `/opt/surebet-server/current` stále ukazuje na baseline `f1127d4` (`/opt/surebet-server/releases/f1127d400576`). Bez systémových inštalácií, zmien hostiteľa, zberu, PulseScore a Telegramu.

## Oddelené nasadenie

- `surebet-offline-opt-fixtures.service`: iba syntetické DemoBetA/B, `127.0.0.1:18791`.
- `surebet-offline-opt-inspector.service`: `--only-export --no-ingest`, `127.0.0.1:18790`. Výhradne tento syntetický export; samostatná SQLite história v `/var/lib/surebet-offline-optimization` (`0700`, 1 deň/8 MB na knihu). Pokračuj cez existujúci tunel; `/` a `/api/books` overené na serveri.
- Obe jednotky sú prechodné (po reboote nezostanú), neprivilegovaný `surebet-server`, `ProtectSystem=strict`, iba loopback, 256 MiB/jednotku, bez swapu, kvóta 10 % jedného CPU/jednotku. Posledný kontrolný odpočet: pamäť cgroup približne 28 MiB Inspector a 23 MiB syntetický producent; špičky približne 29/24 MiB, bez reštartov. To nie je profil zberača.
- Pôvodný staging Inspector na `18790` bol zastavený kvôli portu. Trial dashboard na `8790` zostal aktívny s pôvodným PID; jeho HTTP odpovedalo 200. `surebet-server.target` neaktívny, všetky reálne zberače aj služba scannera vypnuté. Scanner sa skúšal jednorazovo offline, nie ako bežiaca trvalá služba. Monitor a dáta/config/profily/odmietnutia existujúcej inštalácie bez zásahu.

Bežný `surebet-release activate` ani `rollback` sa nepoužil: mení `current`/jednotky/config a môže obnoviť povolené jednotky. Pre návrat pôvodného stagingu je `f1127d4` už cieľom symlinku. Spusť **len** pôvodný Inspector, nie target. Skutočné závislosti `Requires` a `Wants` pôvodného Inspectora neobsahujú zberač ani target (`PartOf` target nespúšťa).

```bash
ssh proxmox-surebet 'systemctl stop surebet-offline-opt-inspector.service surebet-offline-opt-fixtures.service && systemctl start surebet-server-inspector.service && systemctl is-active surebet-server-inspector.service && test "$(systemctl is-active surebet-server.target)" = inactive && ss -ltn "( sport = :18790 or sport = :8790 )"'
```

Očakávanie: stav `active` pre pôvodný Inspector a `inactive` pre target. Over pôvodný dashboard cez tunel. Dáta izolovanej skúšky netreba mazať. Pôvodný Inspector sme znovu nespustili, aby na porte zostal optimalizovaný staging.

## Meranie

Jeden párový beh na profil; obe revízie na tom istom stroji a interpretri, rovnaký vstup, zamrznutý čas a `PYTHONHASHSEED=0`. `tools/remote_deployment_bench.py --small --profile {tipos,fortuna,combined}` sa spustil dvakrát s `PYTHONPATH` príslušnej revízie; `--compare` kontroluje výstupy oboch revízií. Výsledky sú v `/var/lib/surebet-offline-optimization/bench/small-*-1-{baseline,opt}.json`; systémové ochrany v `/opt/surebet-server/offline-optimization/linux-ab.py`. Tipos a Fortuna sú uložené normalizované fixtúry, nie zber/reálne HTTP bookmakerov. Benchmark generuje plnú prvú snímku pre danú veľkosť, šesť delt a heartbeat, meria server aj klienta, SQLite Inspector a scanner.

| Metrika | Tipos: baseline → opt | Fortuna: baseline → opt | Kombinovaný: baseline → opt |
|---|---:|---:|---:|
| Zápasy / trhy / výbery (zhoda) | 90 / 9 483 / 47 124 | 63 / 2 260 / 4 290 | 434 / 12 403 / 53 875 |
| Špička RSS producenta, MiB | 140,02 → 98,00 | 58,45 → 62,41 | 155,61 → 118,89 |
| RSS producenta po snímke, MiB | 95,46 → 98,46 | 56,85 → 57,63 | 117,74 → 113,46 |
| Špička RSS Inspectora, MiB | 104,47 → 74,91 | 52,96 → 56,80 | 109,61 → 84,76 |
| RSS Inspectora po aktualizáciách, MiB | 92,79 → 74,04 | 57,75 → 59,75 | 114,05 → 84,21 |
| CPU exportu, ms | 236,35 → 190,41 | 47,04 → 47,88 | 362,29 → 318,10 |
| Príjem a rozklad snímky, ms | 1 162,34 → 1 025,10 | 182,41 → 232,10 | 1 501,72 → 1 438,39 |
| Aplikácia snímky v Inspectore, ms | 191,29 → 98,73 | 15,15 → 10,17 | 210,59 → 119,24 |
| Veľkosť snímky, MB (10⁶ B) | 9,133 → 8,201 | 2,101 → 1,937 | 12,221 → 11,028 |
| Medián príjmu delty, ms | 24,86 → 35,77 | 118,26 → 163,14 | 9,30 → 13,49 |
| CPU cyklu scannera, ms | 60,54 → 20,14 | 24,57 → 19,14 | 103,38 → 57,83 |
| Celkový wall čas profilu, s | 2,380 → 2,324 | 1,953 → 2,067 | 2,678 → 2,658 |

Na malom Tipose klesla špička RSS producenta o 30 %, Inspectora o 28 % a CPU exportu o 19 %. Na kombinovanom vstupe o 24 %, 23 % a 12 %; CPU scannera o 44 %. Ustálený proces producenta Tipos neušetril RAM. Malá Fortuna ukázala rýchlejšiu aplikáciu, nie menšiu špičku pamäte ani rýchlejšie čítanie. Kombinované HTTP `/api/books`, `/api/tree`, `/api/odds` mali latenciu 1,90 → 2,31 / 3,44 → 2,97 / 2,89 → 4,27 ms; bez konzistentného zrýchlenia. Procesové maximum (`getrusage`) a bodové RSS (`/proc`) sú odlišné odpočty, nie vzorky do spoločného maxima; záťaž a kvóta zvyšujú šum jednotlivých časov. Nie sú to odhady nepretržitej spotreby.

Benchmarky išli sekvenčne v samostatnom systemd cgroup, privátna sieť, 65 % jedného CPU, váha 20, max 5 GiB, `MemorySwapMax=0`, max 110 s na beh. Stop stráž: `MemAvailable < 12 GiB`, CPU PSI `some avg10 ≥ 20 %`, memory PSI `some avg10 ≥ 1 %`, ľubovoľný swap-out alebo >256 stránok swap-in za vzorku. Malé páry: min. dostupná RAM 17 284 MiB, max CPU PSI 19,24 %, memory PSI 0, bez swap-out, najviac 1 stránka swap-in/beh. Prvý plný Tipos skončil na CPU PSI **17,60 → 24,92 %**, pri 16 962 MiB dostupnej RAM, bez nového swapu a memory PSI 0. Nemá výsledok baseline a ďalej sa neeskalovalo; plná Fortuna sa nespúšťala. Hostiteľ mal už pred testom obsadených približne 6,9 GiB swapu. Nový strop pre plnú zostavu *nebol odmeraný*.

## Správnosť a diagnostika

Na Debiane prešlo 26 ingestion scenárov: starý JSON, vyjednaný NDJSON, delty, chýbajúci koncový rámec/prerušenie a rozporný rámec; Inspector neaplikoval neplatnú deltu. `--compare` pre všetky tri páry potvrdil identické snímky, šesť delt, heartbeat a výstup scannera vrátane identít, časov a pokrytia. Kombinovaný syntetický pozitívny prípad: 30 zlúčených skupín, jedna matematická príležitosť 8,02 % po zaokrúhlení (8,026201 % bez neho), nie overená reálna stávka. Samostatný scanner funnel prešiel kontrolami čerstvosti, prehodenia strán, neúplného trhu, jednej rodiny a `reference_only` (predbežný, nie potvrdený). Izolovaný demo scanner: štyri zápasy, nula príležitostí, bez notifikácií; `MATCH_TIER3=0`.

### Jednorazová snímka pre budúci schválený PREMATCH test

Mechanizmus je predvolene neaktívny; nie je súčasťou aktuálneho staging archívu `2fc840c`. Aktivuj iba pri novom schválení, z pracovného adresára budúceho scannera, ako jeho vlastník, s `MATCH_TIER3=0`. Bez prázdneho `request` nevznikne súbor. Ak `prematch.jsonl` už existuje, najprv ho presuň do súkromného archívu; neprepisuje sa.

Na Debiane prešli izolované `surebet.scanner_funnel_tests`, Niké testy a skutočné `--demo --once` s diagnostickou žiadosťou bez siete: vytvoril 3 201 B a spotreboval žiadosť, replay našiel štyri skupiny, 0 potvrdených a 3 predbežné. Regresie zahŕňajú expirovanú žiadosť aj kurzy, rozpočet, zákaz prepísania, neprítomné citlivé polia, odmietnutie FIFO a skráteného záznamu. Test Niké teraz používa čas pôvodnej nahrávky: pred opravou aktuálne hodiny odstránili jeden zo štyroch očakávaných zápasov. Pravidlá zberu a čerstvosti sa nemenia.

```bash
install -d -m 0700 scan_capture
(umask 077; : > scan_capture/request)
```

Žiadosť spotrebuje nasledujúci PREMATCH cyklus, po 5 minútach je neplatná. Výsledok `scan_capture/prematch.jsonl` (`0600`) sa zverejní len celý; najviac 16 MiB, 64 zdrojov, 2 048 kurzov na zápas, s 1 s časovým rozpočtom kontrolovaným pri zápise riadkov (nie preemptívny I/O timeout). Nad limitom sa nič nepublikuje. Súbor neobsahuje surové požiadavky, cookies, hlavičky, linky, tikety, trace ani konto. Obsahuje verejnú zápasovú identitu a normalizované trhy, časy a kurzy; pred prípadným prenosom ho ešte skontroluj a neposielaj mimo diagnostického priestoru bez schválenia.

V izolovanom adresári, s rovnakou revíziou, politikou `reference_only`/settlement a bez prístupu k sieti:

```bash
MATCH_TIER3=0 python -m surebet.scan_capture scan_capture/prematch.jsonl
```

Snímka zachytáva skutočný vstup jedného cyklu **po** ingestion moste, **pred** matcherom. Replay v režime `stateless_post_bridge` zamrazí tento čas a prepočíta párovanie a matematiku. Nejde o výsledok produkčného skenu: chýba kanonický export pred mostom, register párov/ručné override, overlay, obnovenie cien, neskorší okamih vyhodnotenia aj pravidlá odoslania. Replay tak môže vypísať príležitosť, ktorú produkcia nepotvrdí. Na vysvetlenie nuly ulož zároveň agregované dôvody z mosta a stav producentov pre rovnaký cyklus; snapshot sám nedokáže vysvetliť ceny, ktoré do scannera vôbec neprešli.

## Ďalšia brána

Bez ďalšieho schválenia nič živé nespúšťať. Na samostatne schválenej skúške najprv **jedna** natívna kniha počas nízkej záťaže, nie kombinovaný deploy. Zachovať existujúce limity, `CPUWeight=20`, bez swapu pre surebet, `MATCH_TIER3=0`, bez Telegramu/PulseScore, bez obnovy zamietnutých zberačov. Vyžiadaj aspoň momentálnu rezervu z offline stráže, porovnávaj CPU, cgroup RAM/events, PSI, swap, úplnosť a p95 veku; k druhej knihe až po ≥3 úplných prechodoch a ≥30 min bez alarmu. Pri porušení limitu, `401/403/429` alebo dopade na cudzie workloady zastav bez automatického pokusu. Plný Tipos/Fortuna A/B je ďalší offline krok len pri voľnej kapacite, najlepšie na dedikovanom hoste; svoje limity nemožno odvodiť z percent na Macu.

## Presun na druhý hostiteľ bez zapnutia zberu

- Nasadzuj overený Git archív a over SHA-256 na oboch koncoch prenosu. `surebet-release` buduje vlastný venv a pri aktivácii/rollbacku môže reštartovať služby. Trvalý offline hold vlož do samostatných drop-inov pod `/etc/systemd/system` **pred** aktiváciou: všetky roly so sieťovým zberom vrátane prehliadačov a scannera podmieň chýbajúcim `/run/surebet-server/live-approved`. Firewall nedávaj do migrácie. Po každom deployi over efektívne drop-iny, aktívne služby, členov `surebet-server.target` a listenery, nie iba stav samotného targetu.
- Prenášaj cez SSH do adresára prístupného iba rootovi. Zachovaj stav zamietnutia, perzistentné profily, históriu a vlastníctvo; neprenášaj cache, zámky Chromium a X11 ani aktivačné značky v `/run`. Cesty nezabalených rozšírení nechaj stabilné kvôli ich ID. `extensions.env` generuje deploy; konfigurácie, tokeny a profily nepatria do Git archívu. Históriu pôvodného panela a staré benchmarky archivuj oddelene od aktívnej databázy Inspectora.
- Pred povolením siete vyskúšaj skutočné binárky v `PrivateNetwork=yes` proti localhost mockom. Over legacy JSON aj NDJSON, fail-closed pri odmietnutí, scanner capture/replay, monitor, deadline + `BindsTo` na slepých jednotkách a skutočný rollback. Inspector používaj s `--only-export --no-ingest`, loopback listenerom a SSH tunelom. Test mocku nedokazuje platnosť migrovanej browser session.

### Stav na `proxmox2`

- Aplikačný release `ff962f3294663cff299b615bab1c5ed4d3374651` (zlúčenie `feat/remote-server-market-coverage`; mení iba mapovania adaptérov, ich testy a dokumentáciu – `surebet/` mimo `bookmakers/`, `deploy/` aj `pip freeze` sú zhodné s `4cb6851`). Rollback cieľ (`previous`) `4cb685174d8f2407f3a6a1718cee95df37a90514`, starší fallback `79b3f5f83d9d448192468667cb6df07b5d5a0d48`. Overený skutočný `surebet-release rollback` na `4cb6851` aj návrat `activate ff962f3…`. Pôvodný hostiteľ zostal na svojom release. Aktívne sú iba `surebet-server-inspector.service` a `surebet-server-monitor.service`; release nástroj povoľuje target pri boote, ale zberové jednotky sú disabled a blokujú ich `90-migration-hold.conf`. Značky schválenia nie sú vytvorené. Offline overenie v `/var/lib/surebet-offline-ff962f3/` (bez siete, `surebet-server`): evidence 8 adaptérov, `scanner_funnel_tests`, demo + snímka 3 201 B a replay (4 skupiny, 0 potvrdených, 3 predbežné), `--small` A/B proti `4cb6851` (CPU/RSS ±3 %, CPU cyklu scannera kombinovane +6 %, ≈ +2 ms).
- Z Macu: `ssh -o ExitOnForwardFailure=yes -N -L 127.0.0.1:18790:127.0.0.1:8790 proxmox2`. Otvor `http://127.0.0.1:18790/`. Zálohy a historické diagnostiky sú v `/root/surebet-migration/`.
- Oddelený Fortuna watchdog a request wrapper sú viazané na presný release. Pre `ff962f3` platí `/opt/surebet-server/fortuna-retest-ff962f3/` so stavom v `/var/lib/surebet-fortuna-retest-ff962f3/` a prefixom jednotiek `surebet-fortuna-retest-ff962f3-`; od balíka `4cb6851` sa líši iba týmito cestami a tým, že `STOP` z ľubovoľného `/var/lib/surebet-fortuna-retest-*/producer/` blokuje štart. Balík a stav `4cb6851` ostali nezmenené pre rollback; jeho guard pri aktuálnom release odmieta štart. Watchdog vyžaduje presný aplikačný release, bežiaci oddelený Inspector a výslovné schválenie; pri markeri `STOP` odmietne štart. Offline kontrola request policy, prahov a štartu/zastavenia oddeleného Inspectora na `127.0.0.1:18790` prešla. Bez značky `/run/surebet-server/fortuna-retest-approved` guard skončil pred spustením producenta. Ak je test dodatočne schválený, oddelený Inspector priprav ako prvý (`python /opt/surebet-server/fortuna-retest-ff962f3/guard.py inspector`); export producenta má byť iba na `127.0.0.1:18792`. Pri kontrolovanom štarte naďalej vyžaduj ≥14 GiB dostupnej RAM, CPU PSI <10 %, memory PSI <0,3 % a žiadny nový swap-out. Deadline ≤30 min, stop pri <12 GiB, CPU PSI ≥20 %, memory PSI ≥1 %, akomkoľvek novom swap-oute, odmietnutí alebo dopade na susedné workloady.
- Pred prvým schváleným pokusom over, že na pôvodnom serveri nebeží ten istý bookmaker. Ponechaj všeobecný hold, Tier 3, Telegram a PulseScore vypnuté; jednej knihe povoľ iba jej izolovaný test. Z tohto presunu nevznikol dôkaz o aktuálnej dostupnosti živých zdrojov, platnosti session ani o kapacite pri kombinovanom zbere.

### Nadväzujúci release: škálovateľnosť

- `proxmox2` má aktívny `0c25c45795093463d74fb1a5e94ec85aca984856` (`5a8ba3e` fast-forward + oprava pevného limitu CDP fronty). SHA-256 Git archívu: `4649f0280ce732e6d615c5c83b37a8fcbb524758bfa66359cb575bbf880a7279`. Závislosti v novom venv majú zhodný `pip freeze`; systémové balíky ani jednotky sa nemenili.
- `previous` je `ff962f3294663cff299b615bab1c5ed4d3374651`. Oba release adresáre majú vlastný venv a overený `REVISION`. Pri offline návrate pod `/opt/surebet-server/.release.lock` atomicky prepnúť symlink `current` na `releases/<previous>`, potom reštartovať **iba** `surebet-server-inspector.service` a overiť `/api/books`, `/api/ops` a `/api/host` na `127.0.0.1:8790`. Nepoužiť plošné `surebet-release rollback`, pokiaľ má monitor zostať bez reštartu. Návrat sa pri tomto release nevyvolával; nemá migráciu schémy histórie.
- Rovnakým úzkym postupom prebehla aktivácia. Po zmene odpovedali všetky tri API; Inspector má `ingest=false`, monitor rovnakú invokáciu, iba Inspector počúva na `127.0.0.1:8790`. Hashy operačných konfigurácií, stavu zamietnutí a drop-inov `90-migration-*.conf` sú zhodné. Obe schvaľovacie značky sú neprítomné. Pôvodný server nebol použitý.
- Fortuna balík je `/opt/surebet-server/fortuna-retest-0c25c45/{run.py,guard-quota100.py}`, stav `/var/lib/surebet-fortuna-retest-0c25c45/`. Oproti `ff962f3` sa menia iba väzby na release, stav a prefix jednotiek. Zachované: kontrola `STOP` aj v starších balíkoch, samostatné schválenie, limity a deadline, scanner 100 % CPU/100 ms a štart scannera až po úplnom prechode detailov. Kontroly request policy a stráže prešli bez siete; jednotky retestu ostali vypnuté.

Offline regresie: `python -m surebet.tests` na Macu (3.11/3.14) aj z nasadzovaného adresára na Debiane (3.13, `PrivateNetwork=yes`), izolované demo, 10 Node súprav, osem brán integrácie, HTTP fleet a Chrome → lokálny mock → gateway → Inspector → scanner. Po simulovanej blokácii Niké neprišla ďalšia mock požiadavka. Sekvenčná medzera transportu vyvolá novú snímku; zahodenú odpoveď od stávkovky to spätne nedoplní. Neúplný prechod Niké nesmie zmazať zápasy.

A/B na Macu proti `ff962f3`: tri behy na revíziu, `PYTHONHASHSEED=0`, `tools/remote_deployment_bench.py --profile fortuna|tipos --rounds 6`, fixtures škálované na plnú veľkosť. Snímky, delty a heartbeat mali rovnaké otlačky a počty (Fortuna 1 486/139 964/368 748, Tipos 1 713/146 886/1 106 695 zápasov/trhov/výberov).

| Metrika | Pred → po | Zmena |
|---|---:|---:|
| Fortuna: čítanie snímky | 2 709 → 2 302 ms | −15,0 % |
| Fortuna: aplikácia snímky Inspectorom | 252 → 388 ms | +54,0 % |
| Tipos: čítanie snímky | 4 973 → 5 181 ms | +4,2 % |
| Tipos: aplikácia snímky Inspectorom | 311 → 343 ms | +10,4 % |
| Engine: prvý cyklus | 1 689 → 474 ms CPU | −72,0 % |
| Engine: teplý cyklus | 1 735 → 450 ms CPU | −74,0 % |

Cyklus enginu meraný osobitne: tri behy po päť cyklov cez `scale_bench.cycle`, ten istý vstup z oboch profilov, fixné hodiny, začiatky posunuté do budúcnosti a čas pozorovania nastavený na testovací čas (nie dôkaz historickej čerstvosti). Pri 847 skupinách a 80 966 scannerových kurzoch sa zhodovali odtlačky; fixture nemala príležitosti. Čas bridge ostal okolo 71 ms. Tieto výsledky nemerajú produkčné RSS, čas živého zberu ani úplnosť ďalšieho prechodu.

Ďalší krok iba po samostatnom schválení: pri Fortune zmerať CPU, PSI a p95 veku po úplnom prechode a overiť druhé kolo detailov. Posledný živý beh starého releasu mal na konci p95 vek 1 393 s a druhý úplný prechod nepotvrdil. Pre Tipos najprv samostatný release-bound balík a offline stráž s rovnakou politikou terminálneho zastavenia, potom vlastný test plného prechodu a obnovy. Nekombinovať knihy pred individuálnymi výsledkami; inkrementálny engine ostáva na samostatnej vetve.
