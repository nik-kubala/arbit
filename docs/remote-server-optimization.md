# Optimalizácia vzdialeného zberu

Baseline: `f1127d400576816892aee72e7c393a473baa3a69` (`feat/remote-server-deployment`). Nasadenie, nastavenia a stav zberačov na serveri sa nemenili. Žiadne produkčné požiadavky na stávkovky ani PulseScore. Záznamy zo stagingu použité iba na čítanie; do repozitára nešli prevádzkové dáta ani tajné hodnoty.

## Čo ukázal staging

`/var/lib/surebet-staging-test/{events.log,host.jsonl,endpoints.jsonl,snap/}`: počas ~59 min malo CPU hostiteľa priemer 93 %, surebet ~1,65 jadra (max. 2,4), RAM surebet 9,1 GB (max. 14,6 GB). Swap sa naplnil; 17 varovaní CPU a oneskorenia cudzieho LXC. Konfigurácia sa počas behu menila. Dva zásahy ochrany hostiteľa, prvý pri `MemoryHigh=2G` pre Tipos (~4,4–5,8 tis. strán/s): tlak pamäte a swap boli príčinou kolízie s inými službami, nie dôkazom, že vyšší limit vyrieši zber. Pri obmedzenom CPU neskoro prišli hlavičky veľkých snímok aj napriek tomu, že zberač bežal. Záverečný timeout Fortuny bol pozorovaný na klientovi; sám nepreukazuje zastavenie zberu. Pôvodný shutdown problém s exportnými vláknami už rieši baseline (`daemon_threads`); nová cesta prestane serializovať aj pri odpojení klienta.

Potvrdené náklady v kóde: export držal naraz kontrakt, vnorenú kópiu v slovníkoch, celý JSON reťazec a jeho UTF-8 kópiu. Klient držal telo, rozparsovaný strom a normalizovaný kontrakt; Inspector navyše dlhodobo držal surový JSON trhov a tracker znova validoval už validované zápisy. SQLite história ukladá po snímke len počty a neskoršie zmeny, nie nezávislú kópiu všetkých cien. `status` a `collect` Niké opakovane normalizovali aj úplne nezmenené zápasy zo zoznamov. Shared Chromium zostáva samostatná významná záťaž: počas testu ~0,56 jadra a 1,55 GB priemer pre päť PREMATCH kolektorov. Zlepšenie Pythonu nie je meraním pamäte Chromia ani dôkazom, že možno rozbehnúť všetky zdroje naraz.

Tipos pri plnom zbere skutočne zaznamenal približne 1 713 zápasov/146 886 trhov/677 342 kurzov; po obmedzeniach približne 546/26 598 (zápasy/kurzy). Pri neúspešnom exportnom čítaní sa nestratili iba trhy v Inspectore: zmenšil sa publikovaný stav a v úseku pamäťového tlaku boli prechody neúplné. Samotný klientsky timeout zber nezmenšuje. Offline izolujeme dve samostatné náklady (stránkovaný decoded graf a transport), ale bez jednotlivých odpovedí, časov strán a dôvodov ukončenia nevieme rozpočítať, koľko z prepadu spôsobil pomalý prechod, zdroj alebo reštart. Ustálený stav drží natívny aj normalizovaný model; cache normalizovaného modelu je zámerná, aby sa pri nezmenených cenách znovu nemapoval. Nameraná alokačná špička medzi cyklami nie je dôkazom memory leaku ani dominantného GC či kontencie zámkov.

Pri exporte sa legacy JSON aj voliteľné NDJSON rámce zapisujú po zápasoch. Inspector neudržiava duplicitnú legacy surovú cache; nový klient nekonštruuje celý medzistrom JSON. Kontrakt, pôvodné identity a timestamps, hranice fázy a sekvencia delty sa nemenia. Zjednotený dekodér zároveň vyžaduje platný koniec rámcov aj pri prerušení prenosu; neúplná dávka nezamení posledný platný stav.

## Zberače a čerstvosť

| Zdroj | Zmena alebo hranica dôkazu |
|---|---|
| Niké | Zoznamy a detaily bežia striedavo pod tým istým pacerom. V deterministickej simulácii 31 menu/240 detailov: prvý detail 2,42 → 0,22 s, posledný list 2,20 → 4,40 s. Za 10 min zostalo 4,32 požiadavky/s, 31 menu a 38 detailových prechodov; priemerné odstupy detailov bližších zápasov 37,2 → 38,3 s, vzdialených 88,0 → 86,3 s. Zlepšuje sa čakanie pri štarte, nie všetky intervaly. Reálny p95 vek 400 s zatiaľ nebol znovu zmeraný. Detail si zachová vlastný timestamp aj keď príde novší list. |
| Tipos | Pri nezmenenom zápase zachová pôvodný token s natívnym grafom, vymení iba čas potvrdenia. Stránkovanie, objavovanie nových typov trhov, úplnosť a výber trhov bez zmeny. |
| Fortuna | Zastavenie zavrie aj plánovač zberu spiaci do ďalšej úlohy; už nespustí novú požiadavku. Toto je iná chyba než shutdown HTTP exportu vyriešený v baseline. Rozbehnutú sieťovú požiadavku stále ohraničuje jej timeout. |
| Stake | Zachovaná autonómna rotácia, priorita podľa času a plán. Historických 169 turnajov/467 zápasov nedokazuje druhú stranu jedného turnaja. `offset` za prvou stránkou a konzervatívny strop sú overené synteticky; nezvyšovali sme frekvenciu ani nemenili prioritu bez dôkazu o úzkom mieste. |
| DOXXbet | Parser a mapovanie bezo zmien, vrátane pôvodnej opravy. |
| Tipsport PREMATCH | Chýbajúci `tipsport_bulk_views` už nezaberie rozpočet experimentálnymi pohľadmi. Nenulový výslovný zoznam ostáva možný, dôkaz natívnej úplnosti a významu trhov chýba. `429` zastavuje zber; nenahrádza sa novými pokusmi. |
| Tipsport LIVE | Oddelený receiver bez zmeny. Chrome mock: verziová medzera → STALE, po reštarte iba nová úplná snímka → CONNECTED; reálny recovery sa tu netestoval. |
| Synottip | Historické `401` je `auth_required`, nie dôvod na automatické prihlásenie či retry. Záznamy všetkých štyroch športov sa vošli na prvú stranu; `Top`/`Skip`, diera, kratšia stránka a kontrola deklarovaného počtu sú overené offline. |
| Bet365 / Chance | Bet365 skončil na nedokončenej stránke a `socket_closed`, bez potvrdených cien. Zap + CDP fungujú na localhost; nepreukazuje to prístup, platnú session ani zber na reálnej stránke. Chance ostáva doplnok Tipsportu, jeho `403` nie je ďalšia stávkovka ani povolenie na obnovenie. |

## Offline porovnanie

Medián troch párov, Apple Silicon `Mac16,12`, 10 CPU, Python 3.11.15. Jeden oddelený proces producenta, rovnaký vstup, loopback HTTP, Inspector store a zapnutá dočasná SQLite história. Čítanie zahŕňa HTTP a dekódovanie, ktoré pri streame prebiehajú súčasne; aplikácia dávky sa časuje samostatne. RSS je miB procesu, nie linuxová `memory.current`. Prenesené MB sú desiatkové. Snímky Tipos a Fortuna používajú uložené normalizované zápasy a synteticky zväčšený počet trhov. Nie sú záznamom celého behu; najmä Tipos má pri tomto škálovaní 1 106 695 výberov, nie historických 677 342. `combined` pridáva menšie fixture šiestich kníh a 30 spoločných syntetických zápasov; ceny z rozličných záznamov nie sú simultánne.

| Vstup a metrika | Baseline | Optimalizácia | Zmena |
|---|---:|---:|---:|
| Tipos · špička producenta (MiB) | 1 632,48 | 237,56 | −85,4 % |
| Tipos · špička Inspectora (MiB) | 1 723,91 | 656,92 | −61,9 % |
| Tipos · CPU producenta na snímku (ms) | 1 864,50 | 1 524,57 | −18,2 % |
| Tipos · čítanie snímky (ms) | 6 977,87 | 4 500,41 | −35,5 % |
| Tipos · aplikácia snímky (ms) | 557,55 | 307,93 | −44,8 % |
| Tipos · snímka (MB) | 181,04 | 162,05 | −10,5 % |
| Fortuna · špička producenta (MiB) | 1 126,20 | 122,89 | −89,1 % |
| Fortuna · špička Inspectora (MiB) | 1 340,84 | 513,47 | −61,7 % |
| Fortuna · CPU producenta na snímku (ms) | 1 338,20 | 865,94 | −35,3 % |
| Fortuna · čítanie snímky (ms) | 4 541,04 | 2 418,23 | −46,7 % |
| Fortuna · aplikácia snímky (ms) | 457,75 | 228,97 | −50,0 % |
| Fortuna · snímka (MB) | 146,24 | 133,39 | −8,8 % |
| Combined · špička producenta (MiB) | 189,95 | 133,12 | −29,9 % |
| Combined · špička Inspectora (MiB) | 160,50 | 95,55 | −40,5 % |
| Combined · CPU producenta na snímky (ms) | 160,60 | 131,93 | −17,9 % |
| Combined · čítanie snímok (ms) | 371,13 | 251,79 | −32,2 % |
| Combined · aplikácia snímok (ms) | 42,41 | 22,28 | −47,5 % |
| Combined · snímky (MB) | 12,22 | 11,03 | −9,8 % |
| Combined · čítanie delty (ms) | 4,254 | 4,232 | −0,5 % |
| Combined · čítanie prázdnej delty (ms) | 4,115 | 4,233 | +2,9 % |
| Combined · most do engine (ms) | 18,31 | 2,50 | −86,4 % |
| Combined · matcher (ms) | 6,06 | 6,08 | +0,3 % |
| Combined · CPU cyklu scannera (ms) | 31,12 | 15,23 | −51,1 % |
| Combined · celý refresh + cyklus (s) | 0,593 | 0,478 | −19,4 % |
| Niké · CPU: prijatie všetkých listov (ms) | 35,66 | 291,13 | +716,5 % |
| Niké · CPU: prvý zber po listoch (ms) | 296,11 | 0,76 | −99,7 % |
| Niké · CPU: jeden nezmenený cyklus (ms) | 349,45 | 0,68 | −99,8 % |
| Niké · CPU: jeden status (ms) | 330,75 | 0,96 | −99,7 % |
| Niké · špička (MiB) | 168,89 | 92,81 | −45,0 % |

Párový SHA-256 obálky a jednotlivých zápasov (iba náhodná epocha nahradená konštantou) zhodný pre snímky, šesť cyklov zmien a heartbeat. Tipos: 1 713/146 886/1 106 695; Fortuna: 1 486/139 964/368 748; Niké: 800/33 200/115 000 zápasov/trhov/výberov. Zhodný výstup scannera a stav Niké. RSS Inspectora pri Tipose po prvej snímke a šiestich deltách: 1 193,25 → 1 202,66 MiB baseline, 654,53 → 655,12 MiB optimalizácia; nejde o dlhý soak test.

Drobné delty Tipos/Fortuna sa čítali o 0,57/0,25 ms dlhšie. API Inspectora `/api/books`, `/api/tree` a `/api/odds?limit=100` merané na loopbacku: mediány 0,84–4,91 ms, bez konzistentného zrýchlenia. CPU normalizácie nezmenených parsérov na uloženom menšom vstupe bol približne 0,36 s (Tipos 155 zápasov/10 730 trhov), 0,10 s (Fortuna 63/2 260); veľký benchmark škáluje až normalizované dáta. Samotný výpočet arbitráží na 30 skupinách trval v oboch verziách menej než 0,5 ms. Úspora scannera pochádza hlavne z toho, že most pri vyradených zápasoch už neindexuje všetky trhy; v jednooperačných profiloch bez použiteľných zápasov samotný most klesol pri Tipose 201,55 → 5,72 ms a pri Fortune 185,00 → 5,55 ms. Najväčší prínos exportu je pri štarte a resync; bežný idle heartbeat nebol problém. Bez novej závislosti ani kompresie.

Samostatný fázový probe (identický skript nad oboma checkoutmi): Tipos 155 uložených zápasov ×12, strana 100; špička `tracemalloc` pri druhom priechode 351,7 → 298,1 MB (−15,2 %), ustálené sledované alokácie 175,4 MB v oboch, prechod 1 751,6 → 1 723,5 ms, dekódovanie uložených protobuf odpovedí ~103 ms. Počet 1 860 a opätovné použitie normalizácie zhodné. Fortuna: pri zastavení spiaceho plánovača baseline neukončil worker ani do dvojsekundového joinu, optimalizácia 0,26 ms a 0 nových požiadaviek. Syntetický `collect()` pri 2 000 nezmenených zápasoch ~18–20 ms. Probe používajú mock stránkovania/plánovača; výsledky nie sú RSS celého procesu ani latencia rozbehnutého HTTP.

Spustenie rovnakého kódu nad dvoma checkoutmi, z optimalizačného worktree (Python prostredie s `requirements.txt`):

```bash
baseline="$(git worktree list --porcelain | awk '/^worktree .*\/feat\/remote-server-deployment$/ {sub(/^worktree /, ""); print}')"
bench="$PWD/tools/remote_deployment_bench.py"
results="$(mktemp -d)"
for profile in tipos fortuna combined nike-list; do
  rounds=6
  if [ "$profile" = nike-list ]; then rounds=15; fi
  for repeat in 1 2 3; do
    PYTHONHASHSEED=0 PYTHONPATH="$baseline" python "$bench" --profile "$profile" --rounds "$rounds" > "$results/baseline-$profile-$repeat.json" || break 2
    PYTHONHASHSEED=0 PYTHONPATH="$PWD" python "$bench" --profile "$profile" --rounds "$rounds" > "$results/optimized-$profile-$repeat.json" || break 2
    PYTHONPATH="$PWD" python "$bench" --compare "$results/baseline-$profile-$repeat.json" "$results/optimized-$profile-$repeat.json" || break 2
  done
done
printf '%s\n' "$results"
```

Rovnaké checkouty použi na izolované fázy adaptéra. Pre baseline Fortuna je `stop_ok=false` a návratový kód 1 očakávaná reprodukcia chyby, výsledok JSON sa aj tak vypíše.

```bash
PYTHONPATH="$baseline" python tools/native_phase_probe.py tipos --scale 12 --repeat 3 --json
PYTHONPATH="$PWD" python tools/native_phase_probe.py tipos --scale 12 --repeat 3 --json
PYTHONPATH="$baseline" python tools/native_phase_probe.py fortuna --fixtures 2000 --repeat 3 --json
PYTHONPATH="$PWD" python tools/native_phase_probe.py fortuna --fixtures 2000 --repeat 3 --json
```

Pre tabuľku bolo `--rounds 6` (predvolené), pre `nike-list` 15. Starší producent aj čitateľ ostávajú kompatibilní, pozri [HTTP transport](ingestion-architecture.md#streamovaný-http-export). Porovnanie cien je založené na dátach, nie rovnosti JSON whitespace alebo wire bajtov.

## Nula arbitráží: čo sa dá spätne dokázať

Staging: sedem značiek naprieč behom v Inspectore neznamená sedem súčasne použiteľných vstupov scannera. Konečný PREMATCH cyklus mal Tipos 66, Niké 40, DOXXbet 208, Stake 197; Fortuna, Tipsport a Synottip 0; Bet365 bez cien. Spolu 511 vstupných riadkov → 474 skupín po merge (nie 37 potvrdených cross-book párov) → 0 hlásených, predbežných, neplatných či nejednoznačných príležitostí. Fetch 0,0 s, merge 0,4 s, zvyšok 3,6 s; samotný zvyšok nie je profil arbitrage enginu. LIVE scanner bol vypnutý. Ceny z rôznych časov alebo z dvoch značiek Tipsport/Chance sa nesmú kombinovať.

`host.jsonl`, `endpoints.jsonl` a `snap/` nesú stavy, počty a veky, nie kompletný súbor cien s časmi a výsledkami. SQLite história v staging runtime začína pri snímke počtami; neskoršie zmeny vrátane starších replay streamov nie sú kompletná východisková snímka. Preto sa pre staging spätne nedajú spočítať kompatibilné trhy, úplné kombinácie, čerstvé dostupné ceny ani nezávisle overiť, či existovala bezpečná zisková kombinácia. Nula je pozorovanie, nie dôkaz o neprítomnosti príležitostí. Diagnostika sa čítala na mieste; žiadne snímky s cenami, prihlasovacími údajmi ani cudzími dátami sa neprenášali zo servera.

Na starších repo záznamoch `engine_funnel` vyberá stav k zadanému času, vylučuje budúce potvrdenia a používa skutočný ingestion store, most, matcher i klasifikáciu. Nejde o kompletnú simultánnu snímku. Čísla sú pre PREMATCH; jednotky sa medzi stupňami menia.

| Stupeň | Repo 17. 11. 13:07 UTC | Repo 17. 11. 21:08:25 UTC | Kontrola, 6 stávkoviek |
|---|---:|---:|---:|
| Záznamy vstupného stavu pred výberom času (zápasy) | 2 588 | 2 588 | 434 |
| PREMATCH stav k času (zápasy / trhy) | 341 / 11 326 | 1 634 / 13 179 | 434 / 12 403 |
| Po normalizácii a kontrolách mosta (zápasy / trhy / kurzy) | 124 / 5 785 / 15 753 | 365 / 554 / 1 403 | 180 / 180 / 540 |
| Potvrdené skupiny s viac zdrojmi / jednotlivé skupiny | 0 / 124 | 0 / 365 | 30 / 0 |
| Posudzované trhy v engine po párovaní | 5 670 | 554 | 30 |
| Trhy bez úplných požadovaných výsledkov | 1 085 | 189 | 0 |
| Trhy vyradené v moste ako `stale` | 0 | 1 047 | 18 |
| Trhy nevhodné podľa hranice zisku | 4 535 | 365 | 29 |
| DNB vyradené zo samostatnej kombinácie | 50 | 0 | 0 |
| Nájdené potvrdené / predbežné arbitráže | 0 / 0 | 0 / 0 | 1 / 0 |

Ranný vstup po kontrolách mosta obsahoval iba Tipos; večerný iba DOXXbet. Preto ani jeden nemôže doložiť kompatibilný trh, čerstvú kombináciu ani settlement medzi dvoma stávkovkami. Syntetická kontrola poskytla práve jeden taký trh so ziskom nad hranicou; samostatná regresia potvrdzuje, že `reference_only` dovolí len predbežnú arbitráž.

Odlišný počet trhov v moste a engine vzniká zlúčením a výberom trhov. Medzi hlavné dôvody vyradenia zápasov patrili `started` 165/297, `no_participants` 16/86 a `sport_unmapped` 23/256; `unclassified` vyradilo 4 702/1 368 trhov. Potvrdený syntetický zápas overuje aj nezávislý kartézsky súčin čerstvých 1/X/2 výsledkov aspoň dvoch rodín: po šiestich deltách 8,026201 % bez zaokrúhlenia výnosu, scanner hlási 8,02 % po výpočte vkladov. Nič z toho nie je reálna príležitosť. Pri čase stagingu 25. 11. 20:00 UTC staršie repo ceny vyprodukovali 0 použiteľných PREMATCH vstupov; nepoužili sme ich na záver o stagingu.

Opravené v scanneri:

- Ochrana pred prehodenými účastníkmi predtým hlasovala aj podľa expirovaného kurzu a vedela vyradiť obe stávkovky. Teraz hlasuje iba z kurzov, ktoré prešli rovnakými filtrami ako výpočet. Regresia obnoví platnú syntetickú kombináciu 1,50 × 3,60; opačný čerstvý favorit ochranu stále spustí.
- Vzdialený adaptér odmietne snímku alebo deltu s `(bookmaker, source)` odlišným od požadovaného. Cudzí prúd sa nesmie dostať do scannera ani posunúť jeho kurzor. Diagnostika párovania už nezlieva `ambiguous_orientation` do `ambiguous_event`.
- Zamrznutý čas platí pri výbere kontraktného stavu aj vo výpočte čerstvosti v engine. Report rozlišuje neúplné trhy, expiráciu, validáciu vyrovnania a `reference_only`; neprehráva počiatočný stav celých transportných zdrojov (`Health`, TTL a čas prijatia), posledný refresh pred odoslaním ani pravidlá distribúcie. Bet365 ostáva len referenčný. Žiadny z nálezov nepreukazuje stratenú reálnu arbitráž 25. 11.

Experimentálnu vrstvu `MATCH_TIER3` nezapínať kvôli tomuto retestu. Pri jej rozdelení nekonzistentnej skupiny môže zmiznúť celá kniha, nielen člen, ktorý zo skupiny vypadol (`matcher._consistency_split`); nie je to vysvetlenie nuly v bežnom režime ani preukázaný nedostatok predvoleného párovania.

```bash
python -m surebet.engine_funnel --at 2026-11-17T13:07:00Z --phase prematch --max-age-min 10
python -m surebet.engine_funnel --at 2026-11-17T21:08:25Z --phase prematch --max-age-min 10
```

## Offline verifikácia

| Kontrola | Výsledok |
|---|---|
| `python -m surebet.tests` | Python 3.11.15 a 3.14.10, oba prešli (77 / 73 s), jeden existujúci skip v párovacej sade |
| Izolované `python -m surebet.main --demo --once` | Oba interpretre: 4 zápasy, 0 arbitráží, 0 notifikácií; dočasný pracovný adresár a štyri prázdne `TELEGRAM_*` |
| Node jednotkové testy `tools/bet365-cdp` | 9 súprav prešlo, Node 22.23.4 |
| Bookmaker gate + `python -m surebet.ingestion evidence` | Mechanická brána prešla pre 8 adaptérov počas implementácie, finálny evidence výpis pre všetkých 8 prešiel; druhý beh externého skriptu nebol povolený |
| `tools/dashboard_fleet.py --check` | Lokálne: 2,90 % syntetická arbitráž, následný stale a obnova po oboch reštartoch |
| `tools/bet365-cdp/test-e2e*.mjs`, `python -m surebet.tipsport_feed.e2e` | Lokálny Chrome mock CDP/Zap/gateway/Inspector/scanner; po 403 nula ďalších požiadaviek na odmietnutý mock zdroj. LIVE receiver pri medzere STALE, po novej úplnej snímke CONNECTED |
| Súbory nasadenia a rollbacku | Nemenené; syntax overená lokálne. Aktivácia ani rollback cez systemd na serveri sa nespúšťali |

## Kontrolovaný retest po samostatnom schválení

Následnú izolovanú skúšku na cieľovom Debiane, limity a návrat pôvodného stagingu opisuje [offline retest na Linuxe](remote-server-offline-retest.md).

**Pripravené na etapovú skúšku, nie na trvalý súbeh všetkých zberačov.** Orientačná pracovná rezerva na štart prvej natívnej etapy: 6–8 GiB voľnej RAM a približne jedno voľné CPU jadro; ide o kapacitný rozpočet pre jednotlivé etapy, nie predikciu skutočnej spotreby. Plná zostava nemá overený nový strop; historických 9,1/14,6 GB a 1,65/2,4 jadra treba nahradiť linuxovým meraním, nie násobiť percentami z Macu. Pre súbeh všetkých zdrojov preferuj dedikované zdroje. `MemorySwapMax=0`, `CPUWeight=20` a existujúce ochrany zachovať; nepretláčať test zvyšovaním limitov/timeoutov.

1. Ulož `surebet-release releases`, aktívnu revíziu a potvrď stav odmietnutí. Podľa [release postupu](remote-server-deployment.md#etapové-testovanie-na-serveri) vytvor balík z overeného commitu. **Pred aktiváciou aj rollbackom** skontroluj želaný stav a jednotky: release vie reštartovať `active`, `failed`+`enabled` a pri aktívnom targete aj `inactive`+`enabled`. Nestačí vidieť zastavený proces. S výslovným schválením priprav len izolovaný staging bez povolených reálnych producentov, LIVE a upozornení; inak release nespúšťaj. Použi bežný release s offline self-testom a overeným rollback cieľom. Najprv iba loopback replay; trial ani cudzie workloady nemeníme.
2. Po ďalšom schválení spusti jednu natívnu stávkovku, až potom druhú a scanner. Nepúšťaj dve inštancie tej istej stávkovky na spoločný export. Meraj `CPUUsageNSec`, `memory.current/peak/events`, `cpu.stat`, host CPU/PSI/swap, p50/p95 vek cien, stav a deklarované/pozorované pokrytie. Porovnaj zvlášť prvú snímku, vynútený lokálny resync a normálny delta cyklus. Zaznamenaj aspoň tri dokončené prechody a 30 min bez alarmu pred rozšírením etapy.
3. Potom pridaj jednotlivo Niké, DOXXbet a Stake. Pri Niké porovnaj požiadavky/s pri rovnakom nastavení, dokončené menu/reťazce, zdržiavanie detailu a p50/p95 vek zvlášť pre list a detail. Stake sleduj aj s turnajom nad 50 zápasov, iba ak sa taký nájde. Ostatné zdroje a LIVE sú samostatné etapy. Pri 401/403/429, nečakanej záťaži/PSI, swape alebo zhoršení cudzieho workloadu okamžite koniec etapy; žiadny reset denial, obchádzanie ani automatický druhý pokus.
4. Pre nulový výsledok ulož s novým schválením a bez identifikátorov účtu sanitizovaný spoločný snapshot k jednému UTC času + delty a report funnelu. Bez simultánneho vstupu nepovažuj simulovaný pozitívny výsledok za reálny. Telegram zapni až po samostatnom schválení.
