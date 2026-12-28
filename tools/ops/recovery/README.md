# Offline skúška obnovy v1, v2 a jednorazová kontrola pred odstavením

Len pre povereného operátora. Linux, Python 3.13 so štandardným `sqlite3`, reálne aj
efektívne UID 0, efektívne GID 0. `rollback.py` pracuje v aktuálnom adresári
**novej uzavretej snímky**.
Vo v1/v2 `--seal` po skúške pridá jediný súbor `rollback.py` bez prepisu. `--check` všetko
zopakuje bez zápisu výsledku. Nástroj nezbiera dáta, neotvára pôvodné cesty,
nespúšťa služby a nevykonáva návrat do prevádzky.

**ENTRY_ONLY/1** má samostatný [kontrakt](#entry_only1). Dovoľuje iba kontrolu
pred riadeným odstavením. Vo v1/v2 nesmie byť nastavené `RECOVERY_PURPOSE` ani
žiadne `RECOVERY_ENTRY_*`. Neúspech nikdy neoprávňuje zmeniť režim alebo piny.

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

### Formát `inventory.json` v1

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

### V2: uzavretý stav z 28. 12. 2026

V2 vyžaduje presne pôvodných 139 súborov a päť nových. Pred zachytením musí
poverený operátor nezávisle overiť a súkromne uložiť:

1. Autentizovaný inventár W0B z 27. 12. s jeho pôvodným externým SHA-256,
   karanténu, reverzný manifest a doklad služby o plánovaných bodoch 25.–27. 12.
   Každému bodu priraď konkrétnu DB, `.sha256` a `.meta.json`.
2. Pre každého nového zapisovača osobitne: skutočne bežiacu revíziu a odtlačky
   kódu, identitu procesu, zdrojovej DB, cieľového adresára a publikovaných
   súborov, miestny deň a pásmo. Z nezávislého záznamu musí byť jasné, kto
   vytvoril práve tieto položky. Pri časovači dolož aktiváciu časovačom, účinnú
   jednotku, wrapper, konfiguráciu, úspech `backup` aj `verify-latest` a väzbu
   na tú istú publikáciu. Službu možno spustiť aj ručne. Názov, `mtime`,
   čas štartu služby ani manifest samy pôvod nedokazujú.
3. Výlučnosť po odstavení starého Inspectora a časovača a dobehnutí zálohy
   podľa schváleného postupu; žiadny ďalší zapisovač ani rotácia. Porovnaj
   úplný súpis pred aj po kopírovaní, identity, vlastníctvo, práva, časy, veľkosti
   a celé SHA-256 vrátane sprievodných súborov. Over aj 26 aktuálnych DB,
   mapovanie Pilot a stav WAL. Zachovaj celý archív aj karanténu mimo rotácie.

**STOP** pri chýbajúcom alebo rozpornom dôkaze. Stav 68/73, ďalší deň, nové
súbory, zmenený pôvodný materiál alebo iný formát vyžadujú nové posúdenie.
Nič nevynechaj ani spätne nedopĺňaj. Pôvodnú uzavretú snímku možno skontrolovať
aj neskôr s jej pôvodnými pinmi.

#### Presný kontrakt odovzdania

Zachovaj polia a pravidlá v1 s týmito zmenami: `version:2`, `legacy_db:69`,
`legacy_file:75` (69 `.sha256`, 6 `.meta.json`), `daily` pre 26.–28. 12.
a tri povinné objekty `baseline`, `inspector`, `timer`. Všetky archívne cesty
majú jedného priameho rodiča; z iných rolí pod ním smú byť iba pôvodné cesty
`helper`. Všetky dátumy sú `YYYY-MM-DD`, `timezone` vždy `Europe/Bratislava`.

- `baseline` má presne `date` (`2026-12-27`), `timezone`, `evidence` (W0B),
  `schedule` (historický doklad služby), `items` a `daily` (pôvodné tri
  referencie 25.–27. v tvare v1). `items` je nezávisle schválené mapovanie
  pôvodného súpisu na 232 úplných riadkov v1: 67 `legacy_db`, 72 `legacy_file`,
  92 `helper`, 1 `reverse`. Zachovaj ich ID. Prvé dva body nového `daily`
  sú presne posledné dva z `baseline.daily`, tretí odkazuje na DB a metadáta
  nového časovača. Inspector sa medzi plánované body nezapočíta.
- `inspector` aj `timer` majú `snapshot_id` tejto snímky, `baseline_sha256`
  (externý pin objektu `baseline`), `date` (`2026-12-28`), `timezone`, `source`
  (zhodná absolútna `original` aktuálneho BetTrackera v `sqlite`), `writer`,
  `revision`, `evidence` a `items`. V `items` sú v poradí DB (`legacy_db`),
  jej `.sha256` a iba pri časovači jej `.meta.json` (obe `legacy_file`).
  Všetky tri zoznamy `items` sa vzájomne vylučujú a každý riadok vrátane ID,
  roly, pôvodnej cesty, atribútov, veľkosti a digestu musí byť totožný
  s riadkom v hlavnom `items`.
  - `writer: "inspector"`, `revision: "ad37de08e4dbf666de8a57cb6d772682dfa7c59b"`.
    Presný názov `bettracker-1798412400000000-<uuid4>.sqlite`, malé písmená
    a pomlčky. Číslo je začiatok bratislavského dňa v µs od epochy
    (27. 12. 23:00 UTC). Skutočný čas zápisu dolož osobitne. `.sha256` je
    kanonický JSON bez LF: `application_id`, `last_seq`, `sha256`, `size`,
    `user_version`. Žiadne dopísané časové polia.
  - `writer: "surebet-server-bettracker-backup.timer"`,
    `revision: "67f7d55f6ca09331488c68fc9f65c6267cf3643e"`. Navyše len `timer`
    má `created_us`: presné celé µs z oboch autentizovaných manifestov.
    Musia spadať do sekundy 03:19:05 CET, teda názov
    `bettracker-20261228T021905Z-seq<last_seq>-<8 malých hex>.sqlite3`.
    Ak je známy iba štart služby alebo nesedí sekunda, STOP. Neodhaduj µs.
- Každé `evidence` a `schedule` je presne `{"id":"…","sha256":"…"}` pre
  samostatný neprázdny `metadata` s jedinečným digestom. Použi pôvodné bajty
  W0B, historického dokladu a dvoch nezávislých dokladov zapisovačov. Ich obsah
  a správnosť mapovania overuje externý schvaľovateľ. Skript kontroluje väzbu
  na autentizované bajty, nevydáva doklady o pôvode.

Pri všetkých štyroch plánovaných bodoch ponechaj pôvodné kanonické JSON oboch
manifestov s jedným LF podľa `67f7d55f`, vrátane absolútnych ciest, UTC,
`source_db_name` a celého úspešného `verify_result`. Limit jednotlivých
kontrolovaných manifestov je 64 KiB. Týchto päť konkrétnych DB musí byť
osobný BetTracker v2 (Inspector WAL, časovač DELETE). Kontrolujú sa aj údaje
obnovenej DB o verzii, poradí a pri časovači o stave `control`.

Pri `--seal` aj `--check` sa podľa spoločnej cesty `source` overí aj obnovená
aktuálna kópia z roly `sqlite`: `application_id=0x42545452`, `user_version=2`,
tabuľky `events` a `control`, poradie udalostí a riadok riadenia. Zachytenie
musí nasledovať po bode časovača z 28. 12. v tej istej histórii. Udalosti sa
iba pridávajú, preto `MAX(events.seq)` musí byť aspoň `last_seq` tohto bodu.
Uzavretá kópia môže mať WAL aj DELETE (online postup #77 ju prepína na DELETE).
Schéma a poradie samy nedokazujú zhodu histórie ani úplnosť účtovníctva.
Pri výmene DB, prerušení histórie alebo neistej identite zdroja STOP.

**Externé piny:** pred oboma spusteniami v2 exportuj okrem dvoch spoločných
pinov aj `RECOVERY_W0B_SHA256` (pôvodné bajty) a `RECOVERY_BASELINE_SHA256`,
`RECOVERY_INSPECTOR_SHA256`, `RECOVERY_TIMER_SHA256` (každý pre príslušný
samostatne schválený objekt). Pre tieto tri objekty sa SHA-256 počíta z
`json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")`
bez LF, so zachovaním poradia v zoznamoch. Schvaľovateľ vychádza z nezávislých
podkladov, viaže všetky piny na verziu, snímku a účel; uschová ich dôveryhodným
kanálom mimo snímky. Až potom schváli presné bajty celého inventára.
Pri v1 nesmie byť nastavený žiadny zo štyroch pinov v2. Nikdy nemeň verziu
ani sadu pinov po neúspechu.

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

## Zapečatenie a kontrola v1/v2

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

Vyžaduj aktuálne rc=0 a `CHECKED sqlite=93 files=N daily=3` pre v1 alebo
`CHECKED sqlite=95 files=N daily=3` pre v2 s očakávaným N zo súčtu `counts`.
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
Každá DB sa obnovuje samostatne. Spoločný časový rez, logickú konzistenciu
medzi DB a aplikačnú obnovu musí koordinátor overiť osobitne.

## ENTRY_ONLY/1

Iba po osobitnom schválení pre tento konkrétny archív. Platí ochrana ciest,
oprávnení, dôvernosti, izolácie, nezávislého úložiska a limitov vyššie.
Výsledok platí výlučne pre bezprostredné riadené odstavenie v tom istom stále
chránenom okne. Nedovoľuje rotáciu, `predeploy`, nasadenie, spustenie ani návrat
verzie. Definitívna skúška po odstavení má vlastné prísne požiadavky v1/v2.

### Predpoklady a poradie

1. **Pred prvým čítaním** vyžaduj externý dôkaz ohláseného okna najviac 900 s,
   pauzy ručných zápisov, vylúčenia automatických zápisov a rotácie, ukončenia
   rozbehnutých operácií a vyprázdnenia RAM frontov aj trvalého outboxu. Preukáž
   totožnosť všetkých zdrojov vrátane oboch ciest Pilot podľa otvorených súborov
   a ich väzbu na denníky. Časy, počty ani prázdna tabuľka spoločný rez nedokazujú.
2. Počas bariéry porovnaj nezávislé úplné súpisy pred a po zachytení vrátane WAL,
   metadát, atribútov, ACL, aliasov, adresárov, konfigurácie, učenia, histórie,
   zámkov, počítadiel a dokladov. Over význam každého dôkazu, schémy podľa
   pripnutého kódu a nulovú stratu dát vrátane dávok a potvrdení. Over vhodnosť
   studeného alebo schváleného online postupu, úspešné ukončenie a uzavretie
   každého výstupu. Zachovaj karanténu, reverzný manifest a pôvodné bajty.
   Prázdny súbor musí byť preukázateľne neaktívny bez chýbajúceho sprievodného stavu.
3. V samostatnej izolácii z presnej uzavretej kópie aktuálnej knihy vykonaj
   `schema.backup` do nového súkromného cieľa a `schema.restore` zo skutočnej
   dvojice DB + `.sha256` do ďalšieho nového cieľa. Vyžaduj `journal.verify`
   nad obnovenou DB, neporušenú históriu, jeden nový marker a zablokovanú knihu.
   Žiadne dopisovanie manifestov. Uchovaj dvojicu, výsledok a pôvodné doklady
   mimo rotácie. Nevykonávaj aplikačné operácie v kontrolovanom payloade.
4. Pred uzavretím vlož do koreňa pripnutý recenzovaný `rollback.py` bez prepisu.
   Výsledný koreň obsahuje len tento skript, `inventory.json` a `payload/`.
   Externý schvaľovateľ nezávisle porovná a pripne podklady, hotový inventár
   aj skript a nakoniec vydá jednorazové oprávnenie. Ak dôkazy, čas alebo kapacita
   nestačia, **STOP**. Bariéra musí trvať až po odstavenie; každá zmena ju ruší.

### Inventár a väzby

Presné polia koreňa: `version:"ENTRY_ONLY/1"`, `root`, `snapshot_id`, `items`,
`counts`, `baseline`, `pair`, `triple`, `map`, `cut`, `app`. Typy riadkov ako vo v1.
Kanonický JSON a odtlačky objektov ako vo v2. Časy `_us` sú celé µs UTC,
`mtime_ns` celé ns; `start_mono_ns` používa monotónne hodiny rovnakého štartu OS.
Odkaz znamená presne `{id,sha256}` na samostatnú položku. Pre každý doklad
`metadata` vyžaduj vlastné ID a jedinečný odtlačok; každý sa použije práve raz.

- `baseline` presne ako vo v2: pôvodný W0B, historický doklad služby, 232
  nezmenených riadkov, `daily` len 25.–27. 12. 2026. **Žiadne ďalšie `daily`.**
  `pair` a `triple` majú rovnaké polia, názvy, poradie 2 + 3, väzby, formáty
  manifestov a dátum ako `inspector` a `timer` vo v2 s jediným prípustným
  označením `writer:"unknown"`, `revision:"unknown"`, `scheduled:"unknown"`.
  `evidence` potvrdzuje pozorované bajty, mená, atribúty a väzby. Žiadny
  prírastok sa nepočíta ako doložená plánovaná záloha. Miestny deň pôvodného
  `mtime` dvojice musí sedieť, `mtime` nepresiahne `created_us` trojice.
  Skutočnú chronológiu potvrď externe; polnoc v názve nie je čas publikovania.
- Presne 728 zdrojových riadkov: 26 aktuálnych DB, 69 archívnych DB, 75
  sprievodných súborov, 92 `helper`, 1 `reverse`, 412 `config`, spolu 52
  `history` + `learned`, 1 prázdny `artifact`. Ďalej po jednom `offline`
  (opisuje iba snímku), `acl`, `link`, `pin` a 43 `metadata`. Žiadne ďalšie
  súbory, zámenu rolí ani rast archívu nemožno prijať.
- `map`: `snapshot_id`, `acl`, `links`, `pin` (odkazy na pôvodné záznamy
  príslušných rolí), `files`, `directories`, `symlinks`, `graph`.
  `files` je objekt podľa všetkých 728 ID, hodnoty majú `row_sha256` celého
  riadka, `device`, `inode`, `nlink`, `aliases` (všetky ostatné absolútne cesty
  toho inode; presne 46 konfigurácií má aliasy), `acl_sha256`. DB má aj
  `schema_sha256` kanonického poľa riadkov
  `SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name`.
  Očakávané schémy **nezávisle** over podľa konkrétneho vydania a migrácií.
- `directories`: 59 objektov `path,uid,gid,mode,mtime_ns,acl_sha256`;
  `symlinks`: 122 rovnakých objektov navyše s pôvodným textom `target`
  a `resolved` (ID súboru alebo absolútna cesta evidovaného adresára).
  Presne 104 rozličných cieľov. Prípustné sú priame ciele vrátane úvodných
  relatívnych `../`. Skript porovnáva cesty lexikálne. Skutočnú identitu,
  ACL, obsah každého odkazu a úplnosť skupín musí overiť správca pri zbere.
- `graph`: `tracker`, `pending`, `history`, `review`, `registry` sú rozdielne
  ID `sqlite`; `pilots` obsahuje jednu alebo dve jednoznačné dvojice ID
  `{state,journal}` vrátane oboch rolí Pilot. Zdieľané alebo neurčené väzby,
  ďalšia nerozpoznaná kópia príslušnej schémy či nezhoda mapy znamenajú STOP.
- Každý aktuálny DB riadok v `map.files` navyše obsahuje `from_us`, `to_us`
  (kladný interval v rámci `quiet_us` až `captured_us`), `page_size`, `method`
  a `proof` (odkaz na JSON do 64 KiB). `sqlite_snapshot` a `collection_audit`
  vyžadujú pôvodné úspešné metadáta príslušného nástroja. Pri `closed` vyžaduj
  nezávislý záznam `mode:"CLOSED"`, `sidecars:{}`, zhodné `source,source_after`
  (`device,inode,uid,gid,permissions,mtime_ns,bytes`), `output.bytes`,
  `sha256,page_size,page_count,status:"ok",rc:0,integrity_check:"ok",foreign_key_errors:0`.
  Online zdroj môže mať inú veľkosť. WAL/SHM v doklade sa nesmú zameniť medzi
  sebou ani so zdrojmi. Pri online postupe musí byť výsledná kópia DELETE.
- `cut`: `snapshot_id,map_sha256,window_us,quiet_us,captured_us,confirmed_us`,
  celé nuly `ram_pending,in_flight,automatic_writers,manual_writers`, `live:false`,
  `inactive_artifact` (odkaz na prázdny súbor), `proofs` (odkazy na nezávislé
  doklady `before,after,barrier,drain,pilot,ledger,archive,review,state,artifact,quarantine`)
  a tri nezávisle určené SHA-256 projekcií. Každý riadok je kanonické pole JSON
  s jedným LF, v poradí SQLite podľa uvedeného kľúča:
  - `replays_sha256`: `[batch_id]` z `history_replays` podľa `batch_id`;
  - `review_sha256`: `[proposal_id,decision_revision,status]` podľa `proposal_id`;
  - `registry_sha256`: `[kind,bookmaker,source,sport,native,state,canonical,revision,provenance,updated_at,bound,revoked_at]`
    z `mapping_lifecycle` zoradené podľa prvých piatich polí. Posledné dve sú
    `canonical,revoked_at` z ľavého spojenia `verified_binding` tými istými kľúčmi.
- `app`: `snapshot_id,cut_sha256,source` (odkaz na aktuálnu DB), `started_us,finished_us`,
  `code` (SHA-256 použitých modulov pod kľúčmi `backup,restore,journal`),
  `manifest` (odkaz na pravý sidecar do 64 KiB), `backup,restore` (presné návratové
  objekty), `restored_sha256,journal_verified:true,evidence` (odkaz na nezávislý
  protokol). Kontrola vyžaduje zhodu sidecaru, digestu a sekvencie, `last_seq`
  a `control_version` zvýšené o jeden, `stopped:true,restore_pending:true`.
  Časové poradie je prísne: začiatok okna, bariéra, koniec zachytenia, začiatok
  a koniec aplikačnej skúšky, potvrdenie rezu, potom vstup do kontroly.

### Externá autorizácia a výsledok

V čistom prostredí nastav presne `RECOVERY_PURPOSE=ENTRY_ONLY`, spoločné
`RECOVERY_VERIFIER_SHA256`, `RECOVERY_INVENTORY_SHA256` a
`RECOVERY_ENTRY_{W0B,BASELINE,PAIR,TRIPLE,MAP,CUT,APP,AUTH}_SHA256`.
W0B pripína pôvodné bajty; ostatné piny ENTRY pripínajú samostatne schválené
kanonické objekty. Smer väzieb: W0B → baseline → prírastky, mapa → rez →
aplikačný protokol, hotový inventár + skript + jednotlivé piny → AUTH.
Do vnútorných dôkazov nikdy nevkladaj odtlačok výsledného inventára ani AUTH.

AUTH je samostatný súkromný obyčajný súbor `root:root 0600` mimo snímky,
bez odkazov, do 16 KiB, kanonický JSON bez LF. Presné polia:
`purpose:"ENTRY_ONLY"`, `authority:"SHUTDOWN_ONLY"`, `command:"rollback.py --check"`,
`root,snapshot_id,nonce` (nových 32 malých hex znakov pre nonce), `start_us`
(zhodné s `window_us`), `start_mono_ns`, `expires_us` a `pins` (úplné názvy
všetkých deviatich premenných s odtlačkami okrem samotného AUTH a ich hodnoty).

Správca **externe atomicky spotrebuje nonce pred pokusom**, aj pri prerušení.
Pred spustením over zvonka skript funkciou `authenticate` vyššie; po overení
oprávnenia z uzavretého koreňa iba `python3.13 -ISB rollback.py --check < "$AUTH"`.
Pri odvolaní správca zruší platnosť v externom registri a odstráni súbor AUTH.
Kontrola číta otvorený deskriptor pri vstupe, medzi položkami a pri výstupe;
zmena identity, obsahu, zánik odkazu, spätný skok času alebo dosiahnutie skoršej
stenovej či monotónnej hranice zastavia postup. Bez dôveryhodného správcu,
spoločných hodín, vynútenej jednorazovosti a overenia platnosti aj tesne pred
odstavením je výsledok nepoužiteľný. Skript sám nespotrebúva oprávnenia.

Prijmi výhradne aktuálne rc=0 a presný riadok
`ENTRY_ONLY_CHECKED sqlite=95 files=775 historical=3 additions=2 authority=SHUTDOWN_ONLY`.
Skript obnovuje každú DB zvlášť, kontroluje všetkých 75 sprievodných súborov,
osobnú schému knihy v2, migračný doklad, účtovné invarianty a rovnaké prefixy
udalostí, príkazov viazaných na udalosti a zápisov pri piatich bodoch. Sekvencie
nesmú klesať a aktuálna musí dosiahnuť maximum. Porovnáva pokusy, stavy journalu,
zámery, ID tiketov, rodičovské operácie a auditné udalosti, prázdny outbox
a karanténu dávok, projekcie histórie a rozhodnutia identity s auditom a registrom.
Chýbajúci riadok review nedokazuje odvolanie rozhodnutia.

**Hranica overenia:** správca overuje pôvod a obsah externých dokladov, fyzické
oddelenie kópie, zachytenie všetkých zdrojov, aktuálnosť kódu, celé pravidlá
journalu a vecnú správnosť dokladov Pilot, nezávislú skúšku aplikácie, spoločný
rez a jeho nepretržité udržanie. Skript nemá prístup k službám, RAM frontom
ani samostatnej aplikačnej DB. Nepodporovaná historická schéma, nevysvetlený
nesúlad alebo chýbajúci dôkaz znamenajú STOP aj pri platnom odtlačku.

## Ručný návrat po samostatnom schválení (iba v1/v2)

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
`/proc/self/fd` (Linux). V2 vyžaduje systémové údaje pásma `Europe/Bratislava`.
Na Linuxe treba aj `/proc/meminfo` a uvedenú rezervu.
Pre triedu `EntryOnly` zachovaj cestu `tools/ops/recovery` v izolovanej kópii
repa s pôvodnými modulmi `surebet`. Iba syntetická príprava importuje schému
a denník BetTrackera; spustený `rollback.py` ostáva samostatný. Test používa
syntetické súbory, pri skúške funkcie `authenticate` simuluje
vlastníctvo v údajoch `stat`. Produkčný vstup root vyžaduje samostatné overenie.
