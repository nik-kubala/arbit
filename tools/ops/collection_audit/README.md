# Ručná záloha auditu Collection Ops

Iba pre povereného správcu záloh s osobitným súhlasom vlastníka. Samostatný
postup pre jediný audit z revízie `1d755c37`:
`/var/lib/surebet-server/collection-ops/audit.sqlite3`. Všeobecný postup #77
naďalej odmieta vlastníka root. Tento nástroj nemá voľbu zdroja, nespúšťa
služby, nemení limity ani nevykonáva obnovu.

## Pred pokusom

1. Zaúčtuj pokus, over schválenú revíziu služby a **externe vylúč rozbehnuté aj
   nové príkazy Collection Ops** až po kontrolu výsledku. Záznam požiadavky
   a výsledku sú samostatné transakcie. Otvorené nečinné spojenie môže zostať.
   `--coordinated` je potvrdenie správcu; nástroj neoverí prevádzkovú nečinnosť.
   Čítanie môže krátko zadržať commit alebo spôsobiť `SQLITE_BUSY`.
2. Vyžaduj dôveryhodný nezávislý záznam identity z toho istého hostiteľa
   a pohľadu na disky. Vstup `PIN` je súkromný súbor mimo cieľa, jeden
   riadok ôsmich desiatkových čísel oddelených jednou medzerou, ukončený LF:

   ```text
   service_dev service_ino service_uid service_gid parent_dev parent_ino db_dev db_ino
   ```

   Použi `st_dev` a `st_ino`. `service` je `surebet-server` (vlastník služby
   odlišný od root, `0750`), `parent` je `collection-ops` (`root:root 0700`),
   `db` je `audit.sqlite3` (`root:root 0600`, jediný odkaz). Piny neodvodzuj
   pri spustení z kontrolovanej cesty. Chýbajúci alebo neaktuálny záznam = STOP.
3. Iba lokálny ext4, XFS, Btrfs, ZFS alebo tmpfs, overená podpora zámkov
   SQLite, bez aliasov cez bind, rotácie, zmien ciest či oprávnení. Zdrojový
   adresár aj DB musia byť na pripojení služby. Vyžaduje sa jediný súbor,
   hlavička 1/1, DELETE, presná schéma auditu a veľkosť najviac 8 MiB.
   Každý ďalší súbor vrátane WAL, SHM či journalu zastaví postup. Neodstraňuj ho.
4. Over SHA-256 samostatného `backup.py` voči schválenej revízii. Skript
   `root:root 0600` a nový prázdny cieľ `root:root 0700` drž v dôveryhodnom
   strome mimo služby, rotácie a payloadu. Vyžaduj výlučný prístup aj voči
   iným správcom, žiadne ďalšie ACL, symlinky ani zápis skupiny či ostatných
   na predkoch. Cieľ musí podporovať hardlinky a `fsync`. Verejne viditeľné
   cesty skriptu a cieľa nesmú obsahovať citlivé údaje. V ceste cieľa použi
   iba ASCII písmená, číslice, lomky, bodky, pomlčky a podčiarkovníky.

## Spustenie

Linux Debian 13 amd64, systémový CPython 3.13 so SQLite `serialize` a
`deserialize`, util-linux `unshare`, `mount`, `setpriv`, GNU `timeout`,
`/proc`, `nosymfollow`, tmpfs a zapečatiteľný memfd. Bez inštalácií.
Ako root z `/` v čistom prostredí bez trasovania, so zástupnými hodnotami
nahradenými schválenými absolútnymi cestami:

```sh
/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 /usr/bin/python3.13 -ISB '<SCRIPT>' \
  --destination '<EMPTY_PRIVATE_DIR>' --deadline 10 --coordinated < '<PIN>'
```

Poradie je pevné. Limit 1–30 s zahŕňa načítanie pinov, prípravu, zálohu,
overenie a publikovanie. Neprerušiteľné jadrové I/O môže oddialiť skončenie.
`MemAvailable` aj priestor na cieľovom FS musia byť aspoň 12 GiB na začiatku
a 9 GiB pri ďalších kontrolách (počas čakania každých 100 ms). Zvlášť over
kvóty, cgroup a rezervu pri súbežnej záťaži.

Každý pracovník má samostatný privátny mount, PID, IPC a sieťový namespace.
Po kontrole propagácie vznikne na prázdnom `.view` privátny tmpfs a minimálny
koreň iba na čítanie. Obsahuje systémový Python a potrebné knižnice; len prvý
proces vidí celý pripnutý adresár auditu cez RO bind. Po `chroot` a `setpriv`
sa pred importom SQLite overia nulové capabilities vrátane bounding, prázdne
doplnkové skupiny a `no_new_privs`. UID/GID zostávajú vlastníka DB.
Konfigurácia ide jednosmernou rúrou. Žiadny zapisovateľný hostiteľský strom
ani `/proc` nie sú v koreni parsera. Nekompatibilné prostredie znamená STOP.

Prvé spojenie používa `mode=ro`, `query_only`, `BEGIN` a čítanie schémy.
Online Backup API kopíruje do RAM po 16 stranách, bez opakovania pri konflikte,
s kontrolou postupu do 3 s. Druhý proces nezávisle načíta zapečatený obraz,
overí schému, rozmery, integritu, cudzie kľúče a SHA-256. Limit adresného
priestoru parsera je 96 MiB, haldy SQLite 48 MiB. Zmena zdroja, identity
adresárov alebo tabuľky pripojení môže zastaviť aj inak konzistentnú zálohu.

## Prevzatie a W0-D

Vyžaduj aktuálne rc 0, `{"status":"ok"}` a presne dva zatvorené súbory `0600`:
`audit.sqlite3` a `audit.json`. Over oba samostatne vrátane vlastníka,
veľkosti a nového prepočtu SHA-256. V súkromnom JSON skontroluj `status=ok`,
`rc=0`, `integrity_check=ok`, `foreign_key_errors=0`, zhodu `source`
a `source_after`, `page_count × page_size = output.bytes` a `sha256` obrazu.
CLI oba súbory po zatvorení znovu otvorí a overí ich identitu aj odtlačky.
Doklad obsahuje aj režim, limit a namerané údaje o pripojeniach. Nezverejňuj ho.

Pre W0-D priraď súborom samostatné nepriehľadné ID bez bodky. Pri `sqlite`
použi pevnú pôvodnú cestu, vlastníka, `permissions` ako štvorciferný oktál
a `mtime_ns` zo `source`, veľkosť a digest z uzavretej kópie. Pri odvodenej
role `metadata` sú pôvodná cesta, UID, GID, režim a čas `null`. Presun a
nezávislá skúška obnovy patria do nadradeného postupu.

Akýkoľvek iný výsledok vrátane prerušenia po publikovaní, zvyšného `.view`
či `.partial-*` znamená STOP. Zachovaj celý nepotvrdený cieľ, neopakuj bez
nového súhlasu. Na zdroji sa nevykonáva žiadny rollback.

## Syntetické testy iba na vývoji

V dôveryhodnom checkout-e mimo `/tmp`, ako root s povolením vytvárať privátne
namespaces a s uvedenými rezervami. Testovací proces nahradí `/tmp` vlastným
izolovaným priestorom a v dočasnej kópii skriptu nahradí jedinú cestu zdroja.
Používa výlučne vlastné syntetické dáta, porovná aj pripojenia rodiča.

```sh
/usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 /usr/bin/python3.13 -ISB \
  tools/ops/collection_audit/test_backup.py --isolated-dev
```
