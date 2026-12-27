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
nahraď zástupné hodnoty; `NEW` je **nový názov súboru**. Cesty sú viditeľné
v argumentoch procesov, nedávaj do nich tajomstvá.

```sh
/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 /usr/bin/python3 -ISB '<SCRIPT>' \
  --db '<ABS_DB>' --out '<ROOT_PRIVATE_DIR>/<NEW>' \
  --uid '<UID>' --gid '<GID>' --mode WAL --deadline 120 \
  --metadata '<ROOT_PRIVATE_DIR>/<NEW>.json'
```

- Overené na Debian 13, Python 3.13, SQLite 3.46.1, util-linux 2.41.5,
  GNU timeout 9.7. Vyžaduje súkromné mount, PID a sieťové namespaces,
  `/proc`, `nosymfollow`, tmpfs, zapečatený `memfd` a lokálny FS s hardlinkmi
  a `fsync`. Timeout 1–900 s zahŕňa kontroly; na ukončenie rátaj s ďalšími
  sekundami. Proces v neprerušiteľnom kernelovom I/O môže skončiť neskôr.
- DB aj výsledný obraz najviac 512 MiB. Rátaj s približne trojnásobkom
  veľkosti obrazu v RAM plus réžiou, diskovým priestorom na kópiu a rastom
  WAL počas čítania. Pri nedostatočnej rezerve zastav postup.
- Vyžadujú sa absolútne cesty, dôveryhodní vlastníci a stabilné lokálne
  adresáre bez výmen, DDL, rotácie či nepriateľského procesu pod rovnakým UID.
  Zdrojový adresár nesmie byť mountpoint ani obsahovať ďalšie mounty. Cieľový
  adresár musí byť samostatný `root:root 0700`, mimo zdroja a rotácie.
  Výstup aj odlišný súbor `.json` musia byť nové v tom istom adresári.
  `/var/tmp` je vyhradené pre privátny tmpfs. Nepoužívaj aliasy cez bind.
- `WAL` vyžaduje hlavičku 2/2 a existujúce `-wal` aj `-shm`; prípustný je aj
  nulový WAL po skrátení. `DELETE` vyžaduje 1/1 bez žurnálu a bez WAL/SHM.
  Súbory musia byť bežné, s jediným odkazom, rovnakým očakávaným nenulovým
  UID/GID a bez skupinového či verejného zápisu. Chýbajúce súbory nedopĺňaj.

## Výsledok a rollback

Zdroj sa číta cez RO bind, `mode=ro`, `query_only`, `BEGIN` a `SELECT` na
rovnakom spojení ako SQLite backup. Iba kópia sa zmení na `DELETE`. Druhý
proces bez privilégií overí zapečatený obraz v RAM (`integrity_check`, FK).
Root overí SHA-256 zapísaných bajtov a publikuje súbor `0600` bez prepísania.

Konzola vráti iba stav a prípadnú kategóriu chyby. Súkromný JSON `0600`
obsahuje UID/GID, inode, overené príznaky RO bindu, režim, limit, rc a pri
úspechu SHA-256 výstupu. `source_mount_id` patrí pôvodnému pripojeniu.
Prijmi iba **rc 0**, `status=ok` v oboch výstupoch, `rc=0` v metadátach
a zhodu `sha256` s nezávislým prepočtom. Over aj očakávaný obsah a obnovu
v izolácii. Každý iný stav vrátane neúplných metadát alebo
prerušenia po publikovaní znamená STOP. Zachovaj `.failed-*`, `.partial-*`
aj prípadný výstup ako nepotvrdené dôkazy; bez nového schválenia neopakuj.
Rollback na živom zdroji je bez úkonu. Neodstraňuj sidecary, nespúšťaj
checkpoint, nemeň počítadlá ani neobnovuj DB cez bežiacu službu.

## Syntetické testy iba na DEV

Ako root v dôveryhodnej kópii repozitára; testy používajú výhradne vlastné
dočasné súbory a kontrolujú tabuľku pripojení rodiča.

```sh
/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 /usr/bin/nice -n19 \
  /usr/bin/unshare --mount --propagation private --net -- \
  /usr/bin/python3 -ISB tools/ops/test_sqlite_snapshot.py --isolated-dev
```
