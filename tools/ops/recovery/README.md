# Offline skúška obnovy

Len pre povereného operátora. Linux, Python 3.13 so štandardným `sqlite3`, reálne aj
efektívne UID 0, efektívne GID 0. `rollback.py` pracuje v aktuálnom adresári
**novej uzavretej snímky**.
`--seal-cold` pre v3 alebo `--seal` pre v1/v2 po skúške pridá jediný súbor
`rollback.py` bez prepisu. `--check` všetko
zopakuje bez zápisu výsledku. Nástroj nezbiera dáta, neotvára pôvodné cesty,
nespúšťa služby a nevykonáva návrat do prevádzky.

## Studená snímka v3

V3 slúži na samostatný audit celej histórie. Pri [bežnom nasadení a rotácii](../../../docs/redesign-bettracker-api.md#zálohy-pred-nasadením)
over aktuálnu studenú kópiu a návrat na nasadené vydanie. Na historický audit vyber v3 **pred zberom**. V1/v2 kontroluj iba s ich pôvodnými pinmi a skriptom.
Nikdy nekonvertuj neúspešnú snímku ani spätne nedopĺňaj dôkazy.

1. Zastav časovač, počkaj na dobeh služby záloh. Odstav Inspector, collection,
   LIVE a všetky služby aj úlohy, ktoré zapisujú alebo držia otvorenú DB, vrátane
   čitateľov. Dolož skutočné revízie a výlučnosť počas celého zberu, znemožni
   reštart a rotáciu. Jednorazová kontrola procesov nestačí. Otvorená DB alebo
   akýkoľvek `-wal`, `-shm`, `-journal` pri zdroji či kópii znamená STOP.
   Nič neodstraňuj, nevynucuj checkpoint. Uzavretá DB s hlavičkou WAL je prípustná.
2. Mimo rotácie zachovaj celý archív pod pôvodnými názvami, karanténu drž oddelene.
   Každú novú publikáciu s dokladmi archivuj pred ďalšou rotáciou bez prepisu.
   Porovnaj samostatný súpis aktuálneho cieľa s históriou. Pred aj po kopírovaní
   over úplnosť, identity, atribúty, veľkosti a SHA-256. Pre snímku vytvor nové ID
   a samostatný plochý súpis. Výlučnosť a obe kontroly dolož v `cold.evidence`.
3. Iba pri historickej dvojici DB + `.sha256` bez `.meta.json` môže chýbať
   auditd o autorstve. Dvojicu zachovaj bez tvrdenia o autorovi. Pri každej
   trojici dolož proces, revíziu, zdroj, cieľ, účel a väzbu na konkrétne súbory.
   Pri časovači dolož aktiváciu, úspech služby aj `verify-latest` podľa v2,
   pri Ledgeri plánovanú rezerváciu a potvrdenú publikáciu. Samotné meno, čas
   ani dnešný doklad nestačia. Neznámy pôvod, rozpor alebo medzera znamenajú STOP.
4. Po nezávislom schválení zapečať v3. Pred rotáciou aj po nej autentizuj
   a spusti `rollback.py --check` nad **tou istou zapečatenou snímkou** s tými
   istými pinmi, vždy rc=0. Do snímky nič nepridávaj. Dodrž postup `predeploy`
   vrátane `created=true`, `verified=true`, zhody mena a SHA-256, `verify-latest`
   a `status --strict --verify-all` pred rotáciou aj po nej.

### Formát v3

Spoločné polia v1, `version:3`, pôvodný `baseline` z v2 a štyri objekty nižšie.
Použi kanonický JSON a odkazy `evidence` podľa v2. Časy sú celé µs od epochy,
miestny deň podľa `Europe/Bratislava`. `items` obsahuje **celú nezávislú históriu**
vrátane 232 položiek základu. `original` je cesta pri publikovaní, aj keď súbor
už v cieli nie je. Každú cestu zachyť raz. Pre P ďalších dvojíc a T ďalších
trojíc platí `legacy_db = 67 + P + T`, `legacy_file = 72 + P + 2T`. Zachovaj
známu dvojicu a bod časovača z 28. 12. 2026 podľa v2. V ďalších dňoch dvojica
nie je povinná. Ostatné počty a pravidlá ciest ostávajú.

- `history`: `baseline_sha256`, `timezone`, `source` (pôvodná cesta aktuálnej DB),
  `source_identity` (pôvodné `[st_dev,st_ino]`), `items_sha256` (kanonické pole
  riadkov `legacy_db` a `legacy_file` v poradí `items`), `revisions` a `publications`.
  `revisions` mapuje nezávisle schválené plné Git SHA na formát metadát 1 alebo 2.
  Revízia časovača z v2 má formát 1. Všetky `.meta.json` formátu 2 v histórii
  musia mať rovnaké `source_identity` ako aktuálna DB. Po obnove na iný inode
  znamená táto nezhoda STOP. Nikdy neurčuj povolené revízie zo záloh.
  `publications` je pole podľa rastúceho `created_us` z oboch manifestov. Pre
  každú trojicu vrátane historických uveď presne `db` (ID), `created_us`,
  `revision`, `writer`, `purpose`, `evidence`. Pre tri body `baseline.daily`
  použi `baseline.schedule`. Pre každú ďalšiu trojicu musí byť dostupný vlastný
  doklad, aj pre obe staršie trojice W0B mimo `baseline.daily`. Prípustné kombinácie:
  `surebet-server-bettracker-backup.timer` alebo `ledger` s `scheduled`,
  `cli` s `manual` alebo `predeploy`. Ledger a predeploy vyžadujú formát 2.
  `daily` sú posledné tri skutočné `scheduled` v celej histórii, najviac jeden
  za deň. Pri rovnakej identite `seq` nesmie klesnúť až po aktuálnu DB.
  Dvojici priraď iba deň podľa pôvodného `mtime` a názvu, bez poradia v rámci dňa.
- `current`: `snapshot_id`, `history_sha256`, `directory` (pôvodný adresár
  publikácií), `evidence` a `items` (presný zoznam ID súborov v aktuálnom cieli
  vrátane manifestov). Pred prvou rotáciou všetky dvojice a trojice, od prvej
  publikácie formátu 2 najnovšia úplná sada za každý z posledných troch dní
  so zálohou. Chýbajúca, nadbytočná alebo neúplná sada je STOP.
- `timers`: `snapshot_id`, `history_sha256`, `days`. V poli `days` pokry každý
  miestny deň od 28. 12. 2026 po uzavretie vrátane, v poradí. Po odstávke môže
  časovač s `Persistent=true` dobehnúť aj pred 03:15. Dolož zmeškanú aktiváciu
  v dni odstávky a skutočný beh v dni dobehu. Rozhoduje doklad aktivácie.
  Každý deň má jeden záznam s `date`, `outcome` a týmito poľami:
  - `created`: `db` z doloženej publikácie časovača;
  - `rechecked`: `db`, `checked_us`, `revision`, `evidence` o úspešnom
    `created=false` nad posledným vtedy platným dnešným dokladom formátu 2.
    Bod môže pochádzať z Ledgera už po polnoci. Overenie nezmení účel ani čas;
  - `downtime`: `evidence` o odstávke pokrývajúcej neuskutočnenú aktiváciu;
  - `pending`: `evidence` a doložené `due_us` až po uzavretí, iba v posledný
    deň pred skutočným termínom časovača (03:15 + najviac 10 minút).
    Samotný čas uzavretia nedokazuje aktiváciu ani odstávku.

  Ak po `created` alebo `rechecked` nasleduje v ten istý deň ďalšie overenie
  časovačom, pridaj do záznamu `later_recheck` s presne `db`, `checked_us`,
  `revision` a samostatným `evidence` podľa pravidiel `rechecked`. Čas musí byť
  neskorší a najviac `closed_us`. Napríklad po vytvorení o 00:40 a overení
  o 03:19 započítaj jediný bod z 00:40. Dve overenia nevytvoria žiadny bod.
- `cold`: `root`, `snapshot_id`, `source`, `source_identity`, `timezone`,
  `baseline_sha256`, `history_sha256`, `current_sha256`, `timers_sha256`,
  `items_sha256` (celé pole `items`), `evidence`, `closed_us`. Čas uzavretia
  nesmie byť v budúcnosti a každé `mtime_ns` musí byť ≤ `closed_us × 1000`.

Pri oboch spusteniach v3 okrem spoločných pinov požaduj `RECOVERY_W0B_SHA256`
a `RECOVERY_BASELINE_SHA256` z v2 a samostatné externé SHA-256 kanonických
objektov `RECOVERY_HISTORY_SHA256`, `RECOVERY_CURRENT_SHA256`, `RECOVERY_TIMERS_SHA256`
a `RECOVERY_COLD_SHA256`. Tieto štyri piny patria iba v3. Piny
`RECOVERY_INSPECTOR_SHA256` a `RECOVERY_TIMER_SHA256` patria iba v2.

## Vstup od operátora

1. Mimo rotácie priprav nezávislú súkromnú kópiu. Zachovaj celý pôvodný archív aj
   karanténu. Dolož ukončenie zápisov a identitu zdroja každej DB. Pre v3 platí
   úplné odstavenie a zákaz sidecarov vyššie. Iba vo v1/v2 môže otvorenú DB zachytiť schválený
   kopírovací postup SQLite. Neprenášaj samotný hlavný súbor otvorenej DB.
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
   údaje. `offline` je doklad o snímke. Pre v3 najprv dolož aj skutočné vypnutie
   collection a LIVE počas zberu. Presný obsah:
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
python3.13 -ISB "$TRUSTED" --seal-cold
# Pri každej ďalšej skúške zopakuj prípravu a len tieto dva kroky:
authenticate rollback.py || exit 1
python3.13 -ISB rollback.py --check
```

Ukážka patrí v3. Pôvodný postup zapečatenia v1/v2 používa výlučne `--seal`.
Vyžaduj aktuálne rc=0 a `CHECKED sqlite=D files=N daily=3`. D je 93 pre v1,
95 pre v2 a 26 + `legacy_db` pre v3. N je súčet nezávisle overených `counts`.
`SEALED` iba potvrdí inštaláciu po skúške. Pri chybe, signáli, chýbajúcom
výsledku alebo prerušení zastav postup, uchovaj stav, nepouži staré potvrdenie
ani čiastočnú inštaláciu. Nové zapečatenie patrí do novej snímky.

Limity na jedno spustenie: 1 800 s, 8 192 položiek, inventár 8 MiB, marker 4 KiB,
1 GiB na položku, spolu 16 GiB. Pred položkou treba `MemAvailable` aspoň
8 GiB + jej veľkosť + 512 MiB. Operátor navyše stráži rezervu, limity procesu
a čas do údržby. SQLite otvorí uzavretú kópiu cez deskriptor `mode=ro&immutable=1`,
bez úpravy hlavičky, obnoví ju cez `backup` do samostatnej `:memory:` a overí
rozmer, `integrity_check` aj `foreign_key_check` na oboch stranách, po jednej DB.
V3 navyše vyžaduje `quick_check` každej DB aj jej obnovy.
Pri ostatných súboroch overí načítanie celej kópie do RAM a odtlačok. Nepotvrdzuje
význam pôvodných dokladov, platnosť konfigurácie, aktuálnosť externých pinov,
stav služieb, chýbajúci WAL pri zbere ani fyzickú nezávislosť úložiska.
Každá DB sa obnovuje samostatne. Spoločný časový rez, logickú konzistenciu
medzi DB a aplikačnú obnovu musí koordinátor overiť osobitne.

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
Na macOS spúšťaj testy obnovy po jednom behu, aj pri rôznych verziách Pythonu.
Pri súbehu sa preteky pri otváraní `/dev/fd` môžu prejaviť ako `EBADF` a
`SQLITE_CANTOPEN` aj na pôvodnom overovači.
Potrebuje `/bin/sh`, `python3.13` v `PATH`, úplnú pracovnú kópiu vrátane tohto návodu
a producenta BetTrackera (samotný `git archive` vynecháva Markdown),
SQLite s `backup`, `setconfig`, FK a prístup cez `/dev/fd` (Mac) alebo
`/proc/self/fd` (Linux). V2 a v3 vyžadujú systémové údaje pásma `Europe/Bratislava`.
Na Linuxe treba aj `/proc/meminfo` a uvedenú rezervu.
Test používa syntetické súbory, pri skúške funkcie `authenticate` simuluje
vlastníctvo v údajoch `stat`. Produkčný vstup root vyžaduje samostatné overenie.
