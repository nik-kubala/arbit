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
- Pozorovanie `observe()` prebehne v samostatnom krátko žijúcom procese
  pred zápisom. Nemá CLI a nevytvorí súbor. Zlyhanie `inspect` alebo čítania
  ACL vrátane nepodporovaného `getxattr` na ZFS znamená STOP. Nemeň vlastnosti FS.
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
3. Pod zámkami vyžaduj čerstvé úspešné `inspect`, potom pôvodné W0B a W0C.
   Pre každé zvonka autentifikuj skript aj inventár nezávislými pinmi, vyžaduj aktuálne
   `rollback.py --check`, rc 0 a presný očakávaný výsledok. Nezamieňaj
   historický postup s novým zapečatením. Z autentifikovaného W0B vyžaduj
   jednoznačný pôvodný kľúč auditu v `databases` a jeho celé `size`.
   Tento inventár nedokladá zariadenie ani inode. Over každú ďalšiu skutočne
   doloženú väzbu. Konflikt, duplicita či nejasnosť znamená STOP. Nové
   pozorovanie nepotvrdzuje totožnosť DB v čase W0B.

## Nezávislé pozorovanie a prevzatie

Toto je hranica integrácie vnútri už chráneného pokusu. `verified_source`
sú presne overené bajty v pamäti. `ordered_fds` obsahuje všetky pôvodné
nedediteľné FD s `O_NOFOLLOW` (aspoň dva, čísla od 3). Časy sú celé hodnoty
`time.monotonic_ns()` po získaní zámkov, po úspechu W0B a W0C a posledný
prípustný termín. Platia prísne vzostupne; modul navyše vyžaduje menej ako
30 s od úspechu W0C vrátane pozorovania a dokončenia zápisu. Volajúci
stráži čas aj pri čakaní na procesy a rúry; nikdy nepredlžuje termín.

Správca overí totožnosť hostiteľa, boot a pohľad na pripojenia, skutočný
proces služby, jeho štart, schválenú revíziu a väzbu na cestu auditu.
`provenance` je súkromný 32-bajtový SHA-256 presných overených podkladov
o tomto stave, schválenom kóde, W0B/W0C a trvajúcom vylúčení zápisov.
`nonce` je nových 32 náhodných bajtov výlučne pre tento pokus. Všetky
vstupy dodáva správca. Výzva viaže aj poradie, čísla a identity FD zámkov.
Nečíta identitu auditu.

```python
import types

identity = types.ModuleType("w0f_identity")
exec(compile(verified_source, "identity.py", "exec"), vars(identity))
attempt = identity.Evidence(tuple(ordered_fds), locked_ns, w0b_ns, w0c_ns,
                            deadline_ns, original, size, inspect_rc, nonce, provenance)
request = identity.challenge(attempt)
```

1. Pri `None` zastav. Inak spusti jedno priame dieťa na tom istom hostiteľovi,
   v rovnakom mount namespace a s rovnakým nezávisle overeným kódom.
   Odovzdaj výzvu súkromne v pamäti alebo cez FD. Zámky zostávajú iba
   rodičovi. Použi dve nové anonymné rúry; len dieťa má ich zapisovacie
   konce, len správca čítacie. Uzavri nadbytočné kópie. FD 0–2 dieťaťa
   smeruj do `/dev/null`. Bez zdieľaného súboru, prepisovania hodnôt či siete.
2. Dieťa zavolá iba `identity.observe(request, packet_fd, receipt_fd)`.
   Pri `ok is True` a úspešnom zatvorení oboch FD skončí s rc 0, inak zlyhá.
   Pôvodný dôkaz vzniká priamo z dvojitej kontroly metadát cez FD, bez
   staršieho pinu. Správca overí výhradný pôvod prenosu, presne 144 a 32
   bajtov a EOF na oboch rúrach, `hashlib.sha256(packet).digest() == receipt`,
   výzvu `packet[:32]` a vlastný aj detský PID (`!II` od bajtu 32).
   Odtlačok overuje prenos. Autenticitu zaisťuje overený proces, súkromné
   kanály a neprerušená kontrola správcu. Samotný pár bajtových reťazcov nestačí.
3. Pred `record` over skutočný koniec vlastného dieťaťa cez
   `os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)` pod časovým dohľadom:
   očakávaný PID, `CLD_EXITED`, stav 0. Zatiaľ ho nepreberaj cez `waitpid`.
   Po nezávislom overení dokladu, pôvodu a všetkých podmienok správca
   výslovne schváli túto dvojicu a zaznamená `approved_ns = time.monotonic_ns()`.
   Až teraz v rodičovi:

```python
witness = identity.Witness(pid, approved_ns, packet, receipt)
result = identity.record(attempt, checkpoint, witness)
```

`record` opäť overí ukončenie dieťaťa bez čakania, väzbu na pokus, hostiteľa,
boot, pripojenia, všetkých osem polí, veľkosť W0B a podpisy ciest. Zapisuje
výlučne hodnoty skoršieho pozorovania. Žiadny údaj sa nedopĺňa podľa novej
kontroly. Nikdy nezobrazuj ani neprenášaj doklad mimo hostiteľa. Pokus,
výzvu a doklad nepoužívaj opakovane ani cez kópie objektov.

`checkpoint(phase)` je povinná vlastná kontrola správcu. V poradí `entry`,
`mkdir`, `write`, `final` opätovne overí platnosť dôkazov, súhlas, zámky,
zhodu pôvodu služby, vylúčenie zápisov, prevádzkové podmienky a rezervy.
Iba výslovné `True` po úspechu každej kontroly umožní pokračovať. Posledná
je po `fsync`. Pri chybe sprístupni iba fázu. Volajúci v jedinom `finally`
uzavrie kanály, prevezme stav dieťaťa cez `waitpid` a overí ho, uvoľní vlastné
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
Pred uvoľnením zámkov nezávisle over uzavretý nový súbor, jeho identitu,
práva, presnú zhodu s ôsmimi poľami dokladu (`!8Q` od bajtu 48) a SHA-256.
Súkromne zviaž výsledok a odtlačok s pokusom. Pri prerušení, chybe uzatvorenia,
kolízii alebo nejasnosti zachovaj všetko ako nepoužiteľné, bez čistenia,
obnovy či opakovania. Prítomnosť súboru nikdy nedokazuje úspech. Starý
neplatný záznam nikdy neotváraj. Až v samostatnom neskoršom schválenom
okne môže #79 po overení aktuálnosti, pôvodu a odtlačku prijať nový pin na stdin.

**DEV:** ako neprivilegovaný používateľ v prázdnom súkromnom adresári so
samostatným súkromným `TMPDIR` spusti `python3.13 -ISB <cesta>/test_identity.py -v`.
Testy používajú syntetický strom, model hostiteľa, vlastníctva a vlastností ZFS.
Overujú skutočné lokálne dieťa, rúry, `waitid`, zámky a udalosti inotify.
Neoverujú skutočný ZFS, administrátorské dôkazy ani prevádzkovú spôsobilosť.
