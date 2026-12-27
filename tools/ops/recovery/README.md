# Offline skúška obnovy v1

Len pre povereného operátora. Linux, Python 3.13 so štandardným `sqlite3`, reálne aj
efektívne UID 0, efektívne GID 0. `rollback.py` pracuje v aktuálnom adresári
**novej uzavretej snímky**.
`--seal` po skúške pridá jediný súbor `rollback.py` bez prepisu. `--check` všetko
zopakuje bez zápisu výsledku. Nástroj nezbiera dáta, neotvára pôvodné cesty,
nespúšťa služby a nevykonáva návrat do prevádzky.

## Vstup od operátora

1. Mimo rotácie priprav nezávislú súkromnú kópiu. Zachovaj celý pôvodný archív aj
   karanténu. Vyžaduj doklad o ukončení zápisov, pôvode každej DB a neprítomnosti
   potrebného WAL/journalu. Otvorenú DB musí vopred zachytiť schválený kopírovací
   postup SQLite. Neprenášaj samotný hlavný súbor otvorenej DB.
2. Na dôveryhodnom lokálnom úložisku vytvor jedinečný adresár a v ňom iba
   `inventory.json` a `payload/`. Vlastník root, adresáre `0700`, súbory `0600`,
   žiadne ďalšie prístupy cez ACL, odkazy, vnorené mounty, sidecary ani súbežné
   zápisy. Jeden samostatný obyčajný súbor `payload/<id>` na položku, aj pri
   rovnakom obsahu. Bez kontajnerov, rozbaľovania či spustenia obsahu.
3. Z nezávislého súpisu zdrojov a dokladov o zachytení porovnaj všetky identity,
   počty, odtlačky uzavretých kópií, časy, metadáta, verzie a denné body. Obe
   cesty Pilot rozlíš už pri zachytení podľa skutočných otvorených súborov.
   Dôveryhodný SHA-256 presných bajtov schváleného inventára a SHA-256
   recenzovaného skriptu ulož **mimo snímky** spolu s jej ID, cestou a účelom.
   Neodvodzuj ich pri kontrole zo snímky ani z indexu záloh.

### Formát `inventory.json`

UTF-8, presné kľúče bez duplicít. Všetky SHA-256 sú 64 malých hexadecimálnych znakov.

- `version`: celé číslo `1`; `root`: fyzická absolútna cesta pracovného adresára;
  `snapshot_id`: nové náhodné ID (32 malých hexadecimálnych znakov).
- `counts`: objekt počtov podľa rolí. Presne `sqlite:24` (vrátane aktuálneho
  BetTrackera), `pilot_a:1`, `pilot_b:1`, `legacy_db:67`, `legacy_file:72`,
  `helper:92`, `reverse:1`, `offline:1`. Po jednej alebo viacerých položkách
  `config`, `learned`, `history`, `metadata`, `pin`, `acl`, `link`; voliteľne
  `artifact` s kladným počtom. K 67 archívnym DB patrí 67 súborov s príponou
  `.sha256` a 5 s príponou `.meta.json` pridanou k pôvodnej ceste príslušnej DB.
- `items`: pole objektov s kľúčmi `id` (`[A-Za-z0-9][A-Za-z0-9_]{0,63}`),
  `role`, `size` (bajty kópie), `sha256`, `original` (jedinečná kanonická
  absolútna cesta pôvodného súboru), `uid`, `gid`, `mode` (`0[0-7]{3}`, napr. `0640`),
  `mtime_ns` (celé čísla pri UID, GID a čase). Tieto štyri polia opisujú zdroj
  pri zachytení, `size` a `sha256` už uzavretú kópiu. Pri online zbere použi
  hodnoty pred kopírovaním; údaje spred aj po kopírovaní a doklad o uzavretí
  ulož podľa `id` do chránených `metadata`. Prázdny môže byť len `helper` alebo
  `artifact`. Cesty v NFC bez prekrývania, `..`, spätných lomiek, netlačiteľných
  znakov, medzier na okraji častí, aliasov líšiacich sa iba veľkosťou písmen
  alebo cieľov v snímke, `/dev`, `/proc` či `/sys`. Pre `helper`
  uveď cestu pred karanténou; pôvodný reverzný manifest ulož ako `reverse`.
  Pri odvodených dokladoch `metadata`, `pin`, `acl`, `link`, `offline` nastav
  `original`, `uid`, `gid`, `mode`, `mtime_ns` na `null`. Odkazy zachyť ako
  údaje. `offline` je nový doklad iba o snímke, presne
  `{"snapshot_id":"<ID>","closed":true,"offline":true,"collection":false,"live":false}`.
- `daily`: tri vzostupne zoradené objekty `date` (`YYYY-MM-DD` podľa dokladu
  časovača), `db` (rôzne ID `legacy_db`), `sha256` (odtlačok tej DB), `meta`
  (ID príslušného `legacy_file` s pridanou príponou `.meta.json`, bez náhrady
  za `.sha256`), `meta_sha256` (odtlačok tohto súboru).
  Žiadne duplicitné kópie. Pôvod a výber posledných troch plánovaných bodov
  potvrď podľa služby, samotná zhodnosť bajtov ich nerozlišuje.

### Prevod podkladov na položky

- Pri odovzdaní z `sqlite_snapshot.py` vyžaduj úspešný návrat, potvrdený výstup
  aj súkromné metadáta. Pre DB použi pôvodnú cestu zo súpisu, `source.uid`,
  `source.gid`, `source.mtime_ns` a `format(source.permissions, "04o")`.
  Veľkosť je `output.bytes`, odtlačok je `sha256` celého výstupu. Metadáta majú
  vlastné ID, veľkosť, odtlačok a rolu `metadata`. Osobitne zviaž obe ID a stav
  po kopírovaní. Po uzavretí presuň obe položky na tom istom úložisku bez
  prepisu pod samostatné ID bez bodky. Over inode, odtlačky a trvalý zápis
  podľa postupu kopírovania. Živé WAL/SHM patria iba do dôkazov o zachytení.
- Adresáre, symbolické odkazy a opakované záznamy zo súpisu konfigurácie zachyť
  v pripnutých `link`, `acl`, `metadata` a `pin`: pôvodná cesta, typ, vlastník,
  práva, časy, ACL, presný text cieľa odkazu bez jeho nasledovania, skupina
  aliasov podľa zariadenia a inode a väzba na ID príslušných dát. Zachovaj aj
  prázdne adresáre. Pri pevných odkazoch zdroja ulož nezávislé kópie pre rôzne
  cesty alebo jednu kópiu a presnú mapu všetkých aliasov. Tú istú cestu uveď
  v `items` len raz. V `payload` nikdy nevytváraj odkazy. Počty odvoď z overeného
  mapovania; porovnaj jeho úplnosť s pôvodným súpisom vrátane opakovaní.
- Prázdny súbor s príponou DB zachovaj. Až po nezávislom potvrdení, že ide
  o neaktívny súbor bez potrebného sprievodného stavu, ho možno zaradiť ako
  `artifact` s veľkosťou 0. Taká položka sa nezapočíta do overených DB.
  Pri neistote, neúplnom mapovaní alebo nesúlade povinných rolí zastav postup.

## Zapečatenie a kontrola

V čistom privilegovanom shelli bez trasovania nastav `SNAPSHOT`, `TRUSTED`
(absolútna cesta k `rollback.py` v inom súkromnom adresári, oba skripty `root:root 0600`)
a exportuj `RECOVERY_VERIFIER_SHA256`, `RECOVERY_INVENTORY_SHA256` z externého
záznamu pre túto snímku. Over vlastníctvo a neprítomnosť odkazov na celej ceste.
Počas celej operácie zaisti výlučný prístup aj voči iným procesom root.
**Pred každým spustením** over samotný skript zvonka; jeho vlastná kontrola by
po výmene kódu nestačila.

```sh
set -eu
umask 077
cd -P -- "$SNAPSHOT"
authenticate() {
  python3.13 -ISB -c '
import hashlib, os, stat, sys
def identity(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)
path = sys.argv[1]
s = os.stat(path, follow_symlinks=False)
if not (stat.S_ISREG(s.st_mode) and s.st_uid == s.st_gid == 0 and s.st_nlink == 1
        and stat.S_IMODE(s.st_mode) == 0o600 and 0 < s.st_size <= 262144):
    sys.exit(1)
fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
if identity(os.fstat(fd)) != identity(s):
    sys.exit(1)
data = bytearray()
while len(data) < s.st_size:
    block = os.read(fd, min(65536, s.st_size - len(data)))
    if not block:
        sys.exit(1)
    data.extend(block)
ok = (len(data) == s.st_size and not os.read(fd, 1)
      and hashlib.sha256(data).hexdigest() == os.environ["RECOVERY_VERIFIER_SHA256"]
      and identity(s) == identity(os.fstat(fd)) == identity(os.stat(path, follow_symlinks=False)))
os.close(fd)
sys.exit(0 if ok else 1)
' "$1" 2>/dev/null
}
authenticate "$TRUSTED" || exit 1
python3.13 -ISB "$TRUSTED" --seal
# Pri každej ďalšej skúške zopakuj prípravu a len tieto dva kroky:
authenticate rollback.py || exit 1
python3.13 -ISB rollback.py --check
```

Vyžaduj aktuálne rc=0 a `CHECKED sqlite=93 files=N daily=3` s očakávaným N.
`SEALED` iba potvrdí inštaláciu po skúške. Pri chybe, signáli, chýbajúcom
výsledku alebo prerušení zastav postup, uchovaj stav, nepouži staré potvrdenie
ani čiastočnú inštaláciu. Nové zapečatenie patrí do novej snímky.

Limity na jedno spustenie: 1 800 s, 8 192 položiek, inventár 8 MiB, marker 4 KiB,
1 GiB na položku, spolu 16 GiB. Pred položkou treba `MemAvailable` aspoň
8 GiB + jej veľkosť + 512 MiB. Operátor navyše stráži rezervu, limity procesu
a čas do údržby. SQLite otvorí uzavretú kópiu cez deskriptor `mode=ro&immutable=1`,
bez úpravy hlavičky, obnoví ju cez `backup` do samostatnej `:memory:` a overí
rozmer, `integrity_check` aj `foreign_key_check` na oboch stranách, po jednej DB.
Pri ostatných súboroch overí načítanie celej kópie do RAM a odtlačok. Nepotvrdzuje
význam pôvodných dokladov, platnosť konfigurácie, aktuálnosť externých pinov,
stav služieb, chýbajúci WAL pri zbere ani fyzickú nezávislosť úložiska.

## Ručný návrat po samostatnom schválení

1. Zablokuj nasadenie a zápisy dotknutých komponentov, zachovaj STOP, vypnuté
   LIVE a vypnutý časovač, počkaj na dobeh zálohy. Zaznamenaj aktuálne revízie,
   zabezpeč aj novšie dáta a doklady. Zopakuj externé overenie a `--check`.
2. V novom súkromnom cieli podľa `id → original` priprav iba schválené súbory
   návratu. Nikdy automaticky nenasleduj `original` ani odkaz. Over SHA-256
   kópií, vlastníka, práva, `mtime_ns`, ACL a ciele odkazov podľa inventára.
   Vráť spolu predošlý kód, wrapper, jednotky, drop-iny a konfiguráciu vrátane
   retencie podľa pinov. Pri konflikte s novšou konfiguráciou zastav návrat.
3. Ponechaj živé DB, WAL/SHM, novšie fakty, históriu, naučený stav, počítadlá,
   zámky, doklady, celý archív aj karanténu nedotknuté. Obnova dát je osobitný
   zásah výhradne do nového cieľa s kontrolou integrity/FK a zosúladením novších
   faktov pred prepnutím. `helper` ani `reverse` nevracaj automaticky.
4. Až po kontrole kompatibility a oprávnení prepnúť vydanie obnov iba schválené
   jednotky, pri zmene jednotiek najprv `daemon-reload`. Over SHA-256 bežiaceho
   kódu, stav ochrany a tok dát. Chýbajúci dôkaz alebo nesúlad znamená STOP.

## Lokálny test

Ako neprivilegovaný používateľ v prázdnom pracovnom adresári so samostatným
súkromným `TMPDIR` spusti `python3.13 -ISB /cesta/test_rollback.py -v`.
Potrebuje `/bin/sh`, `python3.13` v `PATH`, tento návod a oba skripty spolu,
SQLite s `backup`, `setconfig`, FK a prístup cez `/dev/fd` (Mac) alebo
`/proc/self/fd` (Linux). Na Linuxe treba aj `/proc/meminfo` a uvedenú rezervu.
Test používa syntetické súbory, pri skúške funkcie `authenticate` simuluje
vlastníctvo v údajoch `stat`. Produkčný vstup root vyžaduje samostatné overenie.
