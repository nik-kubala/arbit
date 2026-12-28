# W0-G: volajúci pre povereného správcu

Iba jeden pokus o záznam metadát cez W0-F. Bez obnovy, štartu služieb, zmien
ACL, konfigurácie či prevádzkového stavu. Zápis patrí výlučne `identity.record`.
[Záloha #79](README.md) vyžaduje samostatný neskorší súhlas a nové okno.
Samotný súbor ani úspech `inspect` nikomu nedávajú oprávnenie na zálohu.

**Pred použitím chýba overenie na Linuxe a schválený súkromný rodičovský
proces správcu.** Tento adresár neobsahuje produkčné piny, správcu súhlasov
ani spúšťač s oprávneniami. Bez nich STOP. Nevytváraj náhradný skript, ktorý
iba odráža požiadavky volajúceho.

**Zámky: STOP.** Skutočné režimy oboch súborov sú neznáme. Jediný režim
pripustený v návrhu je `0600` zo syntetického testu. Pred použitím nezávisle
over oba súbory, predkov, podporu a neprítomnosť ACL, pripojenia a účinnosť
`protected_hardlinks`. Neznámy alebo nepodporovaný stav zastavuje postup.
Nemeň režim ani vlastníka a nevytváraj náhradný zámok. Identity, hodnoty
pinov a ACL neuvádzaj vo výstupe ani v protokoloch.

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

Rodič môže byť jednorazový proces správcu spustený len na schválené okno.
Pred odpoveďou na `begin` overí nezávisle vydaný súhlas a atomicky ho
spotrebuje v dôveryhodnej evidencii mimo tejto utility. Pokus zviaže s
`nonce`, hostiteľom, účelom a časom. Počas pokusu samostatne kontroluje
platnosť dôkazov vrátane časovača housekeeping a vypnutia LIVE vrátane
socketu vykonávacieho brokera. Po prevzatí výsledku a potvrdení konca
všetkých procesov skončí. Nevyžaduje sa trvalá služba. Pri nejasnom konci
musí správca ďalej držať výlučnosť; súhlas už nemožno znovu použiť.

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
     `StateChangeTimestamp`. `service`: `pid`, `start` (`ExecMainStartTimestamp`),
     `start_ticks` (pole 22 `/proc/PID/stat`), `code` (pin skutočného
     `surebet/server/collection_ops.py` v pohľade procesu).
     `off_units`: úplný zoznam požadovaných neaktívnych služieb vrátane
     Gateway, Scannera, housekeeping a zálohy BetTrackera. `timer` je
     pripnutý nasledujúci čas zálohy, `timer_margin` kladná rezerva
     v sekundách po konci okna. Časové piny sú celé unixové sekundy.
     Pre `*Timestamp` sa číta `systemctl show --timestamp=unix` (`@…`).
     Pri časovači číta `/usr/bin/busctl` priamo `NextElapseUSecRealtime`
     a `LastTriggerUSec` z `org.freedesktop.systemd1.Timer` v mikrosekundách
     (`t <číslo>`). Nula a `UINT64_MAX` znamenajú STOP. Po odrezaní zlomku
     sekundy musí byť ďalší termín zhodný s pinom a striktne za rezervou;
     posledná aktivácia musí predchádzať `issued`. Lokálny dátum zo `show`
     sa neparsuje. Pre človeka zobrazuj `Europe/Bratislava`.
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
   konca dieťaťa s rc 0, času a prevádzkových podmienok. Pri rc 2 nie je
   potvrdený koniec dieťaťa alebo jeho skupiny. Stav má prednosť aj pri
   následnej chybe odomknutia. Zachovaj výlučnosť a prever stav. Každý iný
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

Výnimka pre zapisovateľného predka platí iba pri získaní prvého pevného
zámku: `/run` musí byť `root:root 0755` na vlastnom tmpfs. Adresár
`/run/lock` musí byť `root:root 01777` na tom istom tmpfs alebo na druhom
tmpfs pripojenom presne na `/run/lock` priamo pod pripojením `/run`.
Obe pripojenia musia mať koreň `/`, jednoznačné zariadenie a zhodu
`mnt_id` s príslušnými FD. Režim adresára nedokazuje topológiu. Správca
nezávisle overí pôvod pripojení a vylúči bind mounty aj mimo viditeľného
stromu. Všeobecná kontrola ciest ostáva prísna.
Oba zámky musia byť existujúce regulárne súbory `root:root` s jediným
odkazom a externe pripnutou dvojicou dev/ino. Vyžadujú sa lokálne dôveryhodné
pripojenia bez aliasov a prekrytia, bez symlinkov a ďalších ACL. Pôvodné FD
predkov zostávajú otvorené až do uvoľnenia. Kontroluj aj väzbu mien na FD,
vlastníctvo, režim a pripojenia. Na súbore musí zostať zhodný aj počet
odkazov, veľkosť, `mtime` a `ctime`; zmeny časov adresára pri práci so
susednými položkami samy osebe zámok nezneplatnia.

Historický postup vyžaduje pre oba zámky `O_RDWR|O_NOFOLLOW|O_CLOEXEC`.
Volajúci najprv overí existujúci súbor cez FD iba na čítanie. Tento FD drží
až do uvoľnenia. Iba overený súbor znova otvorí cez pôvodný FD rodiča
s povinnými príznakmi, bez vytvorenia, skrátenia či zápisu. Pred `flock`
porovná nový FD s pôvodnými metadátami a cestou. Vyžaduje nedediteľný FD
s `O_RDWR`, `O_NOFOLLOW`, bez `O_APPEND`. [W0-F](IDENTITY.md) režim prístupu
neurčuje. Obe kontroly vyžadujú v riadku `lock:` výlučný `FLOCK ADVISORY
WRITE` pre vlastný PID, zhodné zariadenie a inode a celý rozsah súboru.
Zlyhanie znamená STOP bez pokusu s iným režimom.

Pod oboma `flock(LOCK_EX|LOCK_NB)` vyžaduje úspešný `inspect`, raz pôvodný
W0B a potom W0C. Historické kontroly bežia z `/`, s presne
`PATH=/usr/bin:/bin LC_ALL=C LANG=C.UTF-8 TZ=CET HOME=/nonexistent PYTHONDONTWRITEBYTECODE=1`,
`/usr/bin/timeout -k 2s 240s python3 -I -B <absolútna cesta rollback.py> --check`,
vonkajší limit 250 s, rc 0, presný stdout, prázdny stderr. `TZ=CET`
sa používa iba pre tieto historické kontroly. Kontrolné body znovu overujú
piny a prevádzkové podmienky bez opakovania príkazov.

Po každom príkaze (`systemctl`, `busctl`, `inspect`, historické kontroly)
sa overí zánik celej skupiny aj pri rc 0, vnútornom limite (124/137)
alebo chybe komunikácie či časovej kontroly. Nútené ukončenie a prevzatie
ešte neprevzatého dieťaťa zdieľajú s overením skupiny jediný limit 2 s.
Po prevzatí vedúceho procesu sa používa už len `killpg(pid, 0)`: číslo
skupiny môže byť znova pridelené. Neistota vrátane chyby overenia znamená
rc 2 aj pri neskoršej chybe upratovania.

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
prázdny pracovný adresár a samostatný `TMPDIR` mimo neho, oba vlastné
fyzické adresáre s režimom `0700`.
`python3.13 -ISB <absolútna cesta test_caller.py> -v TimingLock Cleanup Boundaries Contracts Controls SimulatedOperation Flow`
používa syntetické dáta. Testy zahŕňajú aj zmenu počas druhého otvorenia,
nesprávny režim FD, nezhodu zariadenia alebo inode v riadku `lock:`
a nejednoznačné či zmenené pripojenie.
Iba na osobitne schválenom Linuxe spusti
`/usr/bin/python3.13 -ISB <absolútna cesta test_caller.py> --linux-system -v PrivateLinux`.
Päť testov overuje stabilitu `_system()` bez výpisu hodnôt, `flock`
a `fdinfo` cez W0-F pred zamknutím, počas držby a po odomknutí vlastného
súboru, anonymný `SOCK_SEQPACKET` a syntetického pozorovateľa cez memfd,
rúry a `waitid`/`waitpid`. Pri druhom zámku prechádza `open_lock` aj
`lock_mounts` súkromným stromom so skutočnými FD, kontrolou ACL a `mnt_id`.
Koreň cesty je presmerovaný; vlastníctvo root, tabuľka pripojení a nastavenie
`protected_hardlinks` sú simulované. Testy nedokladajú pripravenosť
systemd, produkčných zámkov, ACL, ZFS, kvót, historických skriptov ani časových rezerv.
