# W0-F: samostatné potvrdenie identity auditu

Iba pre povereného správcu s osobitným súhlasom vlastníka. Zdroj je výhradne
`/var/lib/surebet-server/collection-ops/audit.sqlite3`. Modul zisťuje metadáta
bez čítania obsahu DB. Nespúšťa [zálohu #79](README.md), obnovu ani služby.
Nemá režim opravy, výber cesty ani vstup pre starý záznam.

Použi presné bajty `identity.py` zo schválenej zlúčenej revízie Git. Pred
spustením nezávisle over SHA-256 podľa externého pinu operátora. Chráň kód aj
predkov pred výmenou, odkazmi a ďalšími prístupmi. Debian 13 amd64, systémový
CPython 3.13 `-ISB` z `/`, čisté prostredie bez trasovania, root:root,
`umask 077`, limit core 0 už pri vstupe. Žiadne citlivé údaje v argumentoch,
prostredí, výpise či protokole výnimiek.

## Hranice príkazov

- Samostatné čítanie: `/usr/bin/python3.13 -ISB '<OVERENÝ_SKRIPT>' inspect`.
  Vyžaduj rc 0 a `ok inspect`. Výsledok platí iba pre túto kontrolu. Nevytvorí
  ani nevypíše pin, nepotvrdzuje prevádzkové podmienky a neoprávňuje na zápis.
- Zápis má iba rozhranie `record()` v procese dôveryhodného volajúceho.
  Predchádzajúci administrátorský postup bol jednorazový. Nasadený spúšťač
  sa nepredpokladá. Bez samostatne overeného volajúceho a dôkazov STOP.

## Povinnosti volajúceho

1. Pred pokusom over súhlas, zaúčtovanie, chránený STOP, všetky stavy OFF
   vrátane collection a LIVE, marker, neprítomnosť údržby a rezervu do časovača.
   Pri vstupe vyžaduj nulové PSI hostiteľa aj efektívnej cgroup pre všetky
   požadované zdroje, `some` aj `full`, `avg10/60/300`. Dodrž schválené
   podmienky OOM, swapu, RAM, cgroup, diskov a kvót vrátane ďalších kontrol.
   Chýbajúci údaj alebo neznámy limit zastaví postup. Vylúč zapisovateľov,
   príkazy Collection Ops, rotáciu, súbežných správcov a zmeny pripojení.
2. V rovnakom jednovláknovom procese otvor všetky existujúce zámky v určenom
   poradí bez vytvárania, skracovania a nasledovania odkazov. Over cesty,
   vlastníctvo a identity. Získaj `flock(LOCK_EX | LOCK_NB)` v časovom limite.
   Od posledného získania až po záverečné kontroly drž všetky FD neprerušene.
   Volajúci sám preukazuje úplnosť, poradie, trvanie a výlučnosť. Modul vzorkuje
   `fdinfo` (FLOCK WRITE aktuálneho PID), príznaky a identity. Tým sa nedá
   vylúčiť krátke odomknutie medzi vzorkami. FD nezdieľaj ani neodovzdávaj.
3. Ešte pred `mkdir` over v tomto poradí pôvodné W0B a W0C. Pre každé zvlášť
   zvonka autentifikuj skript aj inventár nezávislými pinmi, vyžaduj aktuálne
   `rollback.py --check`, rc 0 a presný očakávaný výsledok. Nezamieňaj
   historický postup s novým zapečatením. Z autentifikovaného W0B jednoznačne
   priraď pôvodnú cestu auditu a jeho `st_dev`, `st_ino` v tom istom pohľade
   na disky. Over aj všetky ostatné dostupné historické väzby. Pri chýbajúcej
   dvojici, konflikte či nejasnosti STOP. Nedopĺňaj ju zo súčasného zdroja.

Toto je hranica integrácie vnútri už chráneného pokusu. `verified_source`
sú presne overené bajty v pamäti. `ordered_fds` obsahuje všetky pôvodné
nedediteľné FD s `O_NOFOLLOW` (aspoň dva, čísla od 3). Časy sú celé hodnoty
`time.monotonic_ns()` po získaní zámkov, po úspechu W0B a W0C a posledný
prípustný termín. Platia prísne vzostupne; modul navyše vyžaduje menej ako
30 s od úspechu W0C vrátane dokončenia. Dohľad nad časom zostáva externý.

```python
import types

identity = types.ModuleType("w0f_identity")
exec(compile(verified_source, "identity.py", "exec"), vars(identity))
attempt = identity.Evidence(tuple(ordered_fds), locked_ns, w0b_ns, w0c_ns,
                            deadline_ns, original, db_dev, db_ino)
result = identity.record(attempt, checkpoint)
```

`checkpoint(phase)` je povinná vlastná kontrola správcu. V poradí `entry`,
`mkdir`, `write`, `final` opätovne overí platnosť dôkazov, súhlas, zámky,
vylúčenie zápisov, prevádzkové podmienky a rezervy. Iba výslovné `True`
po úspechu každej kontroly umožní pokračovať. Posledná je po `fsync`.
Pri chybe sprístupni iba fázu. Volajúci v jedinom `finally` uvoľní vlastné
zámky v opačnom poradí a overí uvoľnenie aj čas. Modul ich nikdy neuvoľní.

## Prevzatie

Jediný nový adresár `w0f-identity-<UTC>` pod `/opt/surebet-server/backups`
je `root:root 0700`, mimo rotácie a payloadu. V ňom iba `identity.pin`
`root:root 0600`, osem desiatkových polí s medzerami a LF podľa #79.
Vyžaduje sa lokálny OpenZFS 2.3.2, rodič mimo koreňa datasetu. Pri `mkdir`
vzrastú `size` (položky + 2) a `nlink` (adresáre + 2) o jeden, `mtime=ctime`;
`btime` potomka má nezávislé hodiny. Nový podpis rodiča je ďalej nemenný.
Pôvodní súrodenci sa kontrolujú iba zvonka. Inotify musí zachytiť jediný
očakávaný vznik adresára; môže zlučovať udalosti a nevidí vnútro súrodencov.

Prijmi len čerstvé `result.ok is True`, `result.stage == "record"` a súkromné
`result.leaf` po úspechu celého pokusu vrátane externých kontrol a uvoľnenia.
Súkromne zviaž tento výsledok s pokusom. Pri prerušení, chybe uzatvorenia,
kolízii alebo nejasnosti zachovaj všetko ako nepoužiteľné, bez čistenia,
obnovy či opakovania. Prítomnosť súboru nikdy nedokazuje úspech. Starý
neplatný záznam zostáva nedotknutý. Až osobitne schválený neskorší postup
#79 môže po nezávislom overení aktuálnosti a pôvodu prijať nový pin na stdin.

**DEV:** ako neprivilegovaný používateľ v prázdnom súkromnom adresári so
samostatným súkromným `TMPDIR` spusti `python3.13 -ISB <cesta>/test_identity.py -v`.
Testy používajú syntetický strom, model vlastníctva a vlastností ZFS.
Neoverujú skutočný ZFS, administrátorské dôkazy ani prevádzkovú spôsobilosť.
