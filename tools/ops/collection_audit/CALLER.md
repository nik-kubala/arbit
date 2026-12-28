# W0-G: volajúci pre povereného správcu

Iba jeden pokus o záznam metadát cez W0-F. Bez obnovy, štartu služieb, zmien
ACL, konfigurácie či prevádzkového stavu. Zápis patrí výlučne `identity.record`.
[Záloha #79](README.md) vyžaduje samostatný neskorší súhlas a nové okno.
Samotný súbor ani úspech `inspect` nikomu nedávajú oprávnenie na zálohu.

**Pred použitím chýba overenie na Linuxe a schválený súkromný rodičovský
proces správcu.** Tento adresár neobsahuje produkčné piny, správcu súhlasov
ani spúšťač s oprávneniami. Bez nich STOP. Nevytváraj náhradný skript, ktorý
iba odráža požiadavky volajúceho.

## Podmienky, ktoré dokladá správca

- Vopred zaúčtuj jediný pokus vrátane zlyhania, pod samostatným súhlasom
  vlastníka. Zabezpeč výlučnosť voči ostatným správcom, údržbe, rotácii,
  výmene ciest, zmenám pripojení a zapisovateľom. Vylúč prebiehajúce aj nové
  príkazy Collection Ops až po prevzatie výsledku. Zámky nasadenia
  nekontrolujú klientov socketu Collection Ops.
- Nezávisle dolož účinné jednotky a kód služieb, pôvod procesu a jeho väzbu
  na audit, platný chránený STOP, úplný zoznam vypnutých jednotiek,
  collection OFF, `PHASE_B_LIVE_EXECUTION=0`, `live_enabled=0`, absenciu
  iného LIVE, neporušené ochrany a časovače vrátane ručných a dobiehajúcich
  úloh. Podklady správcu musia rozlišovať historický a aktuálny stav.
- Dokladaj kontinuitu aj medzi kontrolami. Zabezpeč nezávislý dohľad nad
  časom, tlakom, OOM, swapom, kvótami, skupinami a voľným priestorom vrátane
  čakania na I/O. Meraním na zodpovedajúcom systéme dolož rezervu od kontroly
  `mkdir` po koniec vrátane všetkých následných kontrol, `fsync`, prevzatia
  dieťaťa, uvoľnenia zámkov a potvrdenia. Neznáma rezerva znamená STOP.
- Zvlášť autentifikuj schválené bajty `caller.py` a `identity.py` z Git
  archívu pred prvým spustením. Chráň skripty, predkov, systémové programy,
  pôvodné inventáre, ich väzbu na príslušné historické skripty a všetky
  kontrolované dáta pred zápisom a výmenou. Piny pochádzajú mimo nich.
  Potvrď bezpečné správanie historických `--check` a ich presný úspešný výstup.

## Súkromné rozhranie

Debian 13 amd64, root:root, `umask 077`, core 0, bez trasovania, cwd `/`,
iba `PATH=/usr/bin:/bin LANG=C.UTF-8`. Správca spustí vlastné priame dieťa
s argumentmi `/usr/bin/python3.13 -ISB <absolútna cesta caller.py> w0g-once`.
FD 0–2 sú `/dev/null`; jediný ďalší FD 3 je koniec nového nepomenovaného
`AF_UNIX/SOCK_SEQPACKET` páru vytvoreného priamo rodičom. Druhý koniec
ostáva výlučne jemu. `SO_PEERCRED` kontroluje PID rodiča a UID/GID 0.
Pôvod programu rodiča, súhlas, vyčerpanie pokusu a výhradnú držbu FD
musí zabezpečiť správca. Neprenášaj údaje cez argumenty, logy ani prostredie.

Jedna správa je jeden objekt JSON UTF-8 bez duplicitných kľúčov, najviac
65 536 bajtov, bez ďalších FD. Čakanie na prenos najviac 2 s a v rámci
zostávajúceho limitu. SHA-256 sa zapisuje ako 64 malých hexadecimálnych znakov.

1. Na `phase=begin` s novým `nonce` a `scope=w0g.identity.once` rodič
   po jednorazovom zaúčtovaní vráti nasledujúci presný súbor polí:
   - `nonce`, `scope`, `account` (odtlačok účtovného dokladu), `facts`
     (odtlačok overených podkladov vrátane rozsahu, dohľadu a merania),
     `issued`, `expires` (celé unixové sekundy, rozdiel ≤900 s), `reserve_ns`
     (doložená rezerva v ns, kladná a pod 30 s).
   - `host`: `node`, `boot`, `namespace` (dvojica dev/ino mount namespace),
     `mounts` (SHA-256 presného `mountinfo`). `locks`: dve dvojice dev/ino
     existujúcich zámkov v poradí `/run/lock/surebet-shared-timing-deploy.lock`,
     `/opt/surebet-server/.release.lock`.
   - `guard`: samostatne pripnuté `ExecMainExitTimestamp` a
     `InactiveEnterTimestamp`. `service`: `pid`, `start` (`ExecMainStartTimestamp`),
     `start_ticks` (pole 22 `/proc/PID/stat`), `code` (pin skutočného
     `surebet/server/collection_ops.py` v pohľade procesu).
     `off_units`: úplný zoznam požadovaných neaktívnych služieb vrátane
     Gateway, Scannera, housekeeping a zálohy BetTrackera. `timer` je
     pripnutý nasledujúci čas zálohy, `timer_margin` kladná rezerva
     v sekundách po konci okna. Časy systemd sú celé unixové sekundy
     (`--timestamp=unix`, `@…`), pre človeka zobrazuj `Europe/Bratislava`.
   - `caller`, `identity`: piny súborov `{path, sha256}` s absolútnou
     fyzickou cestou. `marker`: rovnaký pin dnešného súboru a samostatné
     `off_sha256` pôvodného W0C. `w0b`, `w0c`: vždy vlastné piny `script`
     a `inventory` a presný reťazec `stdout` vrátane ukončenia riadka.
2. Ďalšie fázy v poradí `locked`, `inspected`, `checked_b`, `checked_c`,
   `approve`, `entry`, `mkdir`, `write`, `final`, `post`, `released`.
   Každá žiadosť nesie `phase`, `nonce`, `binding` (SHA-256 odpovede na
   `begin` po `json.dumps(sort_keys=True, separators=(",", ":"), allow_nan=False)`
   v ASCII). Od `approve` aj `observed` (SHA-256 už overeného paketu).
   Rodič overuje fázu, väzbu, trvanie súhlasu a aktuálnosť všetkých dôkazov.
   Pri `approve` musí osobitne prijať pozorovanie. Len pri úspechu vráti
   žiadosť doplnenú o pôvodné `facts`; inak uzavrie kanál.
3. Posledná žiadosť `finish` má `phase`, `nonce`, `binding` a súkromné
   `proof` s `leaf`, `sha256` a `key` (dev/ino nového pinu). Rovnaké
   potvrdenie s `facts`. Rodič zapečatí výsledok až po overení tejto výmeny,
   konca dieťaťa s rc 0, času a prevádzkových podmienok. Pri rc 2 ostalo
   neprevzaté dieťa; zachovaj výlučnosť a prever jeho stav. Každý iný
   neúspech, strata kanála či prerušenie znamená neplatný pokus. Zachovaj
   stopy bez čistenia, opakovania či otvorenia starého pinu.

## Čo overuje volajúci

Pri vstupe nulové CPU, memory a I/O PSI pre `some/full avg10/60/300`
hostiteľa, vlastnej cgroup v2 a jej nerootových predkov. RAM, dostupné
miesto na cieľovom FS a rezerva konečných `memory.max/high` aspoň 12 GiB,
potom 9 GiB. Ďalšie vzorky kontrolujú formát PSI, nemennosť limitov,
OOM, `pswpout` a použitia swapu cgroup. Vzorkovanie nenahrádza trvalý dohľad.
Pri kontrolách vyžaduje guard `failed/failed`, `exit-code`, kód 1, PID 0,
watchdog 15 s, chýbajúci `live-approved`, aktívny broker, zhodu času,
procesu, kódu a cesty auditu, neaktívne určené služby bez čakajúcej úlohy
a dostatočný odstup od časovača.

Pod oboma `flock(LOCK_EX|LOCK_NB)` vyžaduje úspešný `inspect`, raz pôvodný
W0B a potom W0C. Historické kontroly bežia z `/`, s presne
`PATH=/usr/bin:/bin LC_ALL=C LANG=C.UTF-8 TZ=CET HOME=/nonexistent PYTHONDONTWRITEBYTECODE=1`,
`/usr/bin/timeout -k 2s 240s python3 -I -B <absolútna cesta rollback.py> --check`,
vonkajší limit 250 s, rc 0, presný stdout, prázdny stderr. `TZ=CET` sa
používa iba pre tieto historické kontroly. Kontrolné body znovu overujú
piny a prevádzkové podmienky bez opakovania príkazov.

W0B dokladá iba `databases[absolútna cesta auditu].size`. W0C vyžaduje
historické `marker.present=false`, zhodu `marker.path`, dnešné bajty
`marker.target` + LF a pripnuté vrchné `off_sha256`. Od úspechu W0C musí
do 30 s skončiť aj pozorovanie a prevzatie výsledku. Dieťa pozorovateľa
nemá zámky; dostane overené bajty a výzvu v zapečatenom memfd. Dve rúry,
EOF, kontrola PID, odtlačku a `waitid(WNOWAIT|WNOHANG)` predchádzajú
`record`. Pri zlyhaní sa ukončuje iba vlastné ešte neprevzaté dieťa,
`waitpid(WNOHANG)` s rezervou najviac 2 s na neúspešné ukončenie.
Zámky sa uvoľňujú spätne aj pri chybe. Úspech vyžaduje nezávislé prečítanie
nového pinu, presnú zhodu ôsmich polí, odtlačok a kontrolu odomknutia.

**DEV:** neprivilegovaný súkromný export s overeným W0-F vedľa testu,
prázdny pracovný adresár, oddelený súkromný `TMPDIR`.
`python3.13 -ISB <absolútna cesta test_caller.py> -v` používa syntetické dáta.
Iba v schválenom linuxovom prostredí pridaj `--linux-system` pre dvojité
čítanie `_system()` bez výpisu hodnôt. Testy nedokladajú pripravenosť
systemd, zámkov, ACL, ZFS, kvót, historických skriptov ani časových rezerv.
