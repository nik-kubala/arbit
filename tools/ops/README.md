# Ručná záchranná kópia jednej otvorenej SQLite DB

Iba pre oprávneného operátora. Pred spustením over súhlas, identitu databázy,
jej režim, stabilitu ciest, zámky, kvótu a rezervy. Zaúčtuj pokus v nadradenom
postupe **pred spustením** a zámky drž až po overenie výsledku. Nástroj nevie
potvrdiť, že služba drží DB otvorenú. Nezastupuje BetTracker `predeploy`,
neudeľuje výnimku z limitov, neriadi retenciu ani neposkytuje spoločný časový
rez viacerých databáz. Zatvorená DB patrí do samostatného postupu.

## Spustenie

Over SHA-256 samostatného skriptu oproti schválenej revízii. Ulož ho mimo
zapisovateľných stromov služby pod rootom, bez symlinkov. Ako root z `/`
použi **absolútnu cestu ku skriptu** a povinné `-ISB`. Nahraď zástupné
hodnoty; `NEW` je **nový názov súboru**. Argumenty úvodného príkazu sú
viditeľné, nedávaj do nich tajomstvá.

```sh
/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 /usr/bin/python3 -ISB '<ABS_SCRIPT>' \
  --db '<ABS_DB>' --out '<ROOT_PRIVATE_DIR>/<NEW>' \
  --uid '<UID>' --gid '<GID>' --mode WAL --deadline 120 \
  --metadata '<ROOT_PRIVATE_DIR>/<NEW>.json'
```

- Overené na Debian 13, Python 3.13, SQLite 3.46.1, util-linux 2.41.5,
  GNU timeout 9.7. Vyžaduje súkromné mount, PID a sieťové namespaces,
  `/proc`, `nosymfollow`, tmpfs, zapečatený `memfd` a lokálny FS s hardlinkmi
  a `fsync`. Timeout 1–900 s zahŕňa kontroly; na ukončenie rátaj s ďalšími
  sekundami. Proces v neprerušiteľnom kernelovom I/O môže skončiť neskôr.
- Hlavný súbor aj logický obraz najviac **1 GiB**. Pred čítaním musí byť
  `MemAvailable` aj priestor dostupný na cieľovom FS ≥12 GiB. Pri poklese pod
  9 GiB nastane STOP (`capacity`), s rezervou nad hranicou 8 GiB. Kontrola
  počas práce procesov každých 100 ms a pri prenose po 1 MiB. Operátor navyše
  overí limity cgroup, rast WAL na zdroji a rezervu pri súbežnej záťaži.
- Staging tmpfs má 1 GiB + 32 MiB na réžiu žurnálu, limit jedného súboru je
  1 GiB. Pre čítanie je limit adresného priestoru 256 MiB a SQLite 128 MiB;
  pri obnove sa pripočítajú dve veľkosti obrazu k prvému a jedna k druhému.
  Mapovanie je len na čítanie. Limity procesov nezahŕňajú všetku pamäť FS.
- Vyžadujú sa absolútne cesty, dôveryhodní vlastníci a stabilné lokálne
  adresáre bez výmen, DDL, rotácie či nepriateľského procesu pod rovnakým UID.
  Zdrojový adresár nesmie byť mountpoint ani obsahovať ďalšie mounty. Cieľový
  adresár musí byť samostatný `root:root 0700`, mimo zdroja a rotácie;
  môže byť aj pod ďalším adresárom prístupným len rootovi.
  Výstup aj odlišný súbor `.json` musia byť nové v tom istom adresári.
  `/var/tmp` je vyhradené pre privátny tmpfs. Nepoužívaj aliasy cez bind.
- Vlastník každého adresára na ceste k zdroju musí byť root alebo zadané UID,
  bez zápisu pre skupinu/ostatných (výnimka: root so sticky bitom). Po odobratí
  doplnkových skupín musí mať UID s primárnym GID právo `x` na predkoch,
  `r+x` na priamom adresári a `r` na DB aj každom sidecare. Rozhodujú aj ACL.
  `0750` môže vyhovovať vlastníkovi alebo skupine; nepriechodná cesta skončí
  `source_access`. Nemeň vlastníctvo, oprávnenia ani ACL.
- `WAL` vyžaduje hlavičku 2/2 a existujúce `-wal` aj `-shm`. Prípustný je
  nulový WAL po skrátení alebo WAL dlhší ako 32 bajtov. Dĺžky 1–32 bajtov
  vrátane samotnej 32-bajtovej hlavičky sa preventívne odmietnu.
  `DELETE` vyžaduje 1/1 bez žurnálu a bez WAL/SHM.
  Súbory musia byť bežné, s jediným odkazom, rovnakým očakávaným nenulovým
  UID/GID a bez skupinového či verejného zápisu. Chýbajúce súbory nedopĺňaj.
  **Otvorený audit Collection Ops `root:root` je vylúčený** aj pri hlavičke
  1/1 bez žurnálu. Ojedinelé pozorovanie bez otvoreného FD nestačí pre studenú
  kópiu. Vyžaduje sa samostatný schválený postup so zaručenou nečinnosťou.

## Výsledok a rollback

Každý interný krok prevezme svoju konfiguráciu cez zapečatený `memfd` iba
na čítanie (do 64 KiB), overí ju a deskriptor zatvorí. UID/GID sa zmenia
v procese pred `setpriv`. Interné identity zostávajú mimo argumentov a prostredia.

Zdroj sa číta cez RO bind, `mode=ro`, `query_only`, `BEGIN` a `SELECT` na
rovnakom spojení ako SQLite backup. Iba kópia sa zmení na `DELETE`. Druhý
proces bez privilégií má vlastný mount namespace so zakrytým adresárom zdroja.
Overí zapečatený obraz v RAM a vráti výsledky `integrity_check` a
`foreign_key_check` pre súkromný JSON. Root porovná SHA-256
znovu prečítaného výstupu s digestom tohto obrazu a publikuje `0600` bez prepísania.

Konzola vráti iba stav a prípadnú kategóriu chyby. Súkromný JSON `0600`:

- `source` opisuje hlavný súbor pred čítaním: `uid`, `gid`, `device`, `inode`,
  `bytes`, celé `mode` zo stat, `permissions` a `mtime_ns`. `output` má rovnaké
  polia. `page_count × page_size = output.bytes` zahŕňa potvrdené dáta WAL;
  `source.bytes` sa môže líšiť. `sha256` patrí výslednému obrazu.
- `source_mount_id` patrí rodičovi; `pre_bind_mount_id`, `bind_mount_id` a
  namerané `mount_flags` po remounte patria súkromnému namespace. Režim DB,
  identita sidecarov, časový limit, stav a rc sú samostatné polia.

Prijmi iba **rc 0**, `status=ok` v oboch výstupoch, `rc=0` v metadátach
a zhodu `sha256` s nezávislým prepočtom. Over aj očakávaný obsah a obnovu
v izolácii. Každý iný stav vrátane neúplných metadát alebo
prerušenia po publikovaní znamená STOP. Zachovaj `.failed-*`, `.partial-*`
aj prípadný výstup ako nepotvrdené dôkazy; bez nového schválenia neopakuj.
Rollback na živom zdroji je bez úkonu. Neodstraňuj sidecary, nespúšťaj
checkpoint, nemeň počítadlá ani neobnovuj DB cez bežiacu službu.

## Odovzdanie W0-D

Vytvor OUT a META (`.json`) mimo plochého payloadu na tom istom koreňovom
súborovom systéme. Až po úspešnom ukončení CLI over oba zatvorené súbory,
ich veľkosti a samostatné SHA-256. Nadradený postup priradí každému vlastné
nepriehľadné ID bez bodky a samostatne uloží rolu a cestu. Presuň každý súbor
bez prepísania (`renameat2` s `RENAME_NOREPLACE`), over inode a digest pod
novým ID a vykonaj `fsync` oboch adresárov. Pri kolízii, inom zariadení alebo
čiastočnom presune STOP; bez ďalšej kópie DB a bez opakovania pokusu.

## Syntetické testy iba na DEV

Ako root v dôveryhodnej kópii repozitára; testy používajú výhradne vlastné
dočasné súbory a kontrolujú tabuľku pripojení rodiča. Vyžadujú podporu POSIX
ACL na dočasnom FS a rovnaké počiatočné rezervy ako CLI.

```sh
/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 /usr/bin/nice -n19 \
  /usr/bin/unshare --mount --propagation private --net -- \
  /usr/bin/python3 -ISB tools/ops/test_sqlite_snapshot.py --isolated-dev
```

`--isolated-dev --large` vyberie výlučne jeden veľký syntetický test. Iba
samostatne po schválení, bez inej veľkej sady, s externým časovým limitom
a dohľadom nad rezervou ≥10 GiB RAM a ≥9 GiB voľného disku. Vstupná kontrola
testu vyžaduje >15 GiB RAM, >13 GiB na dočasnom FS a >10 GiB na `/`.
