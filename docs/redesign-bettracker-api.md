# BetTracker v2 v Classic Inspectore

**Výlučne ručný režim.** Záložka **BetTracker** vedie na `/operator/bettracker/`.
Na aktívnej karte A otvorí **Skontrolovať vklady** návrh, nie tiket. Hosťovský
pomocník len vyberie riadok. Nevypĺňa osobné údaje, nepodáva stávku a jeho
odpoveď nie je dokladom o prijatí. Tento postup nemení zber ani pravidlá Scannera.

## Pred prvým zapnutím

1. Vlastník určí jedinú autoritatívnu knihu, výpisy ku dňu prechodu, súkromné
   úložisko a nezávislé šifrované miesto záloh. Zastav pôvodný osobný writer
   aj všetky jeho kópie. Nezlučuj v1, JSON a demo. Nepoužívaj produkčné súbory na test.
2. Použi lokálny súborový systém so zámkami a hardlinkami, SQLite ≥ 3.37 so STRICT,
   `umask 077`, existujúce adresáre 0700 a súbory 0600 pod UID služby, bez symlinkov.
   DB, WAL, SHM, zálohy i kľúč patria mimo Git, webroot, synchronizáciu a logy.
   Iný proces pod tým istým UID nie je bezpečnostne izolovaný. Over dôveryhodnosť
   celého pôvodu Inspectora; finančné trasy nesprístupňuj cez čítaciu proxy.
3. Vlastník si mimo aplikácie uloží náhodných 32 bajtov v podobe 64 malých hex
   znakov. Súbor `--bettracker-auth-file` obsahuje iba **SHA-256 z ASCII týchto
   znakov**, 64 malých hex znakov a jeden LF. Výmena odtlačku odvolá starý kľúč.
   Nepoužívaj heslo do stávkovky. Kľúč zadávaj iba do odomknutia; nezadávaj ho do URL.
4. Pred navádzaným postupom dolož použiteľnosť časových okien na autorizovaných
   časových vzorkách oboch zdrojov. Over trh, pravidlá účtu, rozsah platnosti,
   možné zrážky a zaokrúhľovanie výplaty. Bez preukázateľnej čistej dolnej hranice
   nenastavuj `payout_verified`. Výsledky syntetických testov na uvoľnenie nestačia.

### Offline prevod a obnova (Python)

Príklad rozhrania pre odstavenú **SQLite v1**; `povodna`, `zaloha_v1`, `nova`
sú operátorom zvolené absolútne `pathlib.Path`. Ciele musia byť nové.

```python
from time import time_ns
from surebet.inspector.redesign import bettracker_schema as schema

kontrola = schema.backup(povodna, zaloha_v1)
prevod = schema.migrate(povodna, nova, now=time_ns() // 1000)
```

Pre pôvodný JSON najskôr samostatne archivuj a over presné bajty, potom ho odovzdaj
`migrate` namiesto SQLite. `None` znamená výslovne odsúhlasený prázdny začiatok,
nie chýbajúci súbor. Over digest zdroja, počty, zostatky a nevyriešené položky.
Rovnaký vstup a cieľ vrátia uložený protokol; odlišný vstup cieľ neprepíše.
`migration_receipt`, `legacy_*` a `legacy_map` zachovajú pôvod a väzby. Starý
pending blokuje peniaze bez obratu. Každú nohu dolož alebo výslovne vylúč;
starú výplatu už zahrnutú v hotovosti nepripisuj opäť. Nepotvrdená história
znamená neúplný výkaz.

Classic Inspector spúšťaj s jeho existujúcimi nastaveniami a týmito argumentmi:

```text
--host 127.0.0.1 --operator-origin http://127.0.0.1:18790
--bettracker-db CESTA_K_V2 --bettracker-scanner-state CESTA_K_FINALNEMU_STATE
--bettracker-auth-file CESTA_K_ODTLACKU --bettracker-backups ADRESAR_ZALOH
```

Pôvod je miestny koniec operátorského tunela, nie verejná adresa. Hosťovská príprava
vyžaduje presne tento pôvod a miestny pomocník `127.0.0.1:18791`. Nové riziko
vyžaduje tiež existujúci `--collection-socket`, zdravý zber, aktuálnu akčnú
ponuku PREMATCH A a finálny Scanner. Bez prvej trojice `--bettracker-*` nie sú
trasy; neúplná konfigurácia je chyba. Pri nedostupnej DB sa nevytvorí náhradná.
Bez overenej dennej zálohy sú nové záväzky blokované, doklady možno evidovať.
Cieľ záloh nesmie byť adresár DB. Operátor overuje pripojenie, šifrovanie a fyzické
oddelenie disku. Nezálohuj samotný otvorený súbor SQLite kopírovaním.

## Zálohy pred nasadením

Ledger a `surebet-server-bettracker-backup.timer` (03:15 + najviac 10 minút, `Europe/Bratislava`)
majú spolu jeden plánovaný pokus za deň. `backup --scheduled` môže znovu overiť dnešný doklad
tej istej DB a cieľového adresára (`created=false`); nemení čas ani nerotuje súbory. Dnešná
historická kópia bez dokladu spôsobí `backup_daily_limit`. `predeploy` a pôvodný `backup` bez
príznaku vyžadujú novú kópiu. Všetky ciele zdieľajú tri pokusy denne, odstup aspoň hodinu
aj cez polnoc. Pokus sa rezervuje až po kontrole a výlučnom zamknutí cieľa, pred kopírovaním.
`backup_busy` pri súbehu s náhľadom ani odmietnutie práv 0755 limit nečerpajú. Po rezervácii
sa počíta aj zlyhanie alebo prerušenie procesu. Po prvom pokuse v čase T zostávajú najviac
dva: druhý najskôr T + 1 h a tretí hodinu po skutočnom druhom pokuse.
Pri DB zachovaj `<DB>.lock`, `<DB>.writer.lock`, `<DB>.backup.lock` a `<DB>.backup.json`
(0600). Pri zmene cieľa ani pri návrate verzie ich nepremiestňuj a nenuluj.

1. Po schválení zaisti výlučný prístup, zaznamenaj revízie služieb, zálohuj konfiguráciu,
   naučený stav, jednotky a drop-iny. Pri overovaní pôvodných snímok vyžaduj ich vlastné
   piny a pôvodný `rollback.py --check` rc=0.
   **Pred každým studeným zberom** zastav časovač, počkaj na dobeh služby záloh a odstav
   Inspector, collection, LIVE a všetky ostatné služby a úlohy so zápisom alebo otvorenou DB
   vrátane čitateľov. Zabráň reštartom. Over neprítomnosť otvorených DB, WAL, SHM a žurnálov
   počas zberu. Nejasnosť znamená STOP. Do skončenia kontrol povoľ iba kroky tohto postupu.
2. Pred prvou rotáciou skopíruj celý archív po karanténe na nezávislé súkromné úložisko mimo rotácie,
   vrátane `.sha256` a existujúcich `.meta.json`. Zachovaj názvy, vlastníka, práva a `mtime`
   (určuje deň starého Ledgera). Pred každou ďalšou rotáciou doplň všetky nové publikácie
   s dokladmi bez prepisu histórie. Nepouži pevné odkazy. Porovnaj každý súbor v cieli s archívom
   podľa pôvodného názvu, atribútov a SHA-256. Prvé dve kontroly nižšie zopakuj aj nad archívom.
   Na oboch miestach vyžaduj rc=0, `ok=true` pri `verify-latest`, `ready=true`, prázdne
   `history_failures` a `total_verified_count = total_backup_count` podľa úplného súpisu.
   Over zhodu mena a celého SHA-256 najnovšej DB. Podľa dokladov Ledgera, časovača a služby
   zachovaj posledné tri skutočné plánované body aj vtedy, keď ich cieľ už neobsahuje.
   Ledger môže vytvoriť bod hneď po polnoci. Časovač s `created=false` len overí dnešnú
   publikáciu. Predeploy ani ručný beh sa tým nestanú plánovaným bodom. Odstávku dolož.

   V tom istom studenom okne priprav [novú snímku v3](../tools/ops/recovery/README.md#studená-snímka-v3).
   Chýbajúci historický auditd pre autorstvo dvojice DB + `.sha256` sám neblokuje novú snímku.
   Nepripisuj jej autora. Vyžaduj nezávislé piny, dôkaz výlučnosti a pôvodu každej trojice,
   obnovu každej DB a čerstvé `rollback.py --check` rc=0 **pred rotáciou**. Zapečatenú
   snímku, priebežne dopĺňaný archív a karanténu drž oddelene. Nesúlad alebo chýbajúci doklad znamená STOP.
3. V `/etc/surebet-server/bettracker-backup.env` (root:root 0600) zachovaj existujúce cesty,
   nastav `BETTRACKER_BACKUP_RETENTION=3` (iná hodnota je chyba). Predvolené limity sú 36 h
   a `BETTRACKER_BACKUP_BUSY_TIMEOUT=10`. DB i zálohy majú oddelené adresáre 0700 vlastníka služby.
   Over, či `ReadWritePaths` služby záloh pokrývajú cieľ aj rodičovský adresár skutočnej DB
   (zámky, doklady, dočasné `.bt-limit-*`).
   Príkazy spusti z overeného vydania ako `surebet-server`. Vzor predpokladá `BT` ako absolútnu
   cestu k `deploy/bin/surebet-bettracker-backup`, `DB` a `DIR` podľa skutočnej konfigurácie.
   Súbor číta systemd; pri `runuser` výslovne odovzdaj cesty a prípadné vlastné nastavenia
   `SUREBET_PYTHON`, `--busy-timeout` a `--max-age-hours`. Výstupy JSON uchovaj súkromne.

   ```bash
   runuser -u surebet-server -- "$BT" verify-latest --backup-dir "$DIR" --json
   runuser -u surebet-server -- "$BT" status --db "$DB" --backup-dir "$DIR" --strict --verify-all --json
   runuser -u surebet-server -- "$BT" prune --db "$DB" --backup-dir "$DIR" --dry-run --json
   ```

   Pri každej chybe zastav postup. Pri `history_verification_failed` prever `history_failures`;
   úspešné overenie najnovšej kópie nestačí. Až po kontrole archívu a náhľadu spusti:

   ```bash
   runuser -u surebet-server -- "$BT" predeploy --db "$DB" --backup-dir "$DIR" --retention 3 --json
   ```

   Pri chybe zastav nasadenie. Pre `predeploy` vyžaduj rc=0, `created=true`, `verified=true`,
   zopakuj `verify-latest` a `status --strict --verify-all` nad cieľom po rotácii s rovnakými
   podmienkami. Vo všetkých troch výsledkoch sa musí zhodovať názov súboru (`filename`,
   v stave `latest_filename`) aj celé `sha256`. Novú trojicu aj doklad archivuj mimo rotácie
   a zopakuj obe kontroly archívu. Znovu autentizuj a spusti `rollback.py --check` s rc=0
   **nad tou istou nezávislou snímkou zapečatenou pred rotáciou**, s pôvodnými pinmi.
   Nič do nej nedopĺňaj. Ďalšie automatické skripty musia
   volať `predeploy`; `schema.backup` je určená na samostatnú offline migráciu.
4. Použi spolu kód Inspectora, wrapper, službu a časovač z rovnakého vydania. Vykonaj `daemon-reload`,
   skontroluj účinné `ReadWritePaths`, obnov iba dotknuté jednotky a over ďalší beh,
   SHA-256 bežiaceho kódu a čerstvé dáta. LIVE zostáva vypnuté. Pri návrate po úspešnom
   `rollback.py --check` vráť spolu pôvodné verzie, jednotky a pôvodnú retenciu zo zálohy env.
   Zachovaj živú DB aj jej WAL, nové fakty, doklady, limity a karanténu. Obnovuj iba do nového cieľa.

**Rotácia:** až po úplnej kontrole novej publikovanej kópie vrátane metadát a skúšobnej
obnovy zostane najnovšia overená kópia z každého z posledných troch rôznych dní so zálohou.
Platí aj bez zadanej retencie: `predeploy` môže nahradiť dnešnú plánovanú kópiu.
Neplatné a nerozpoznané súbory ostanú na preverenie. Samostatný `prune` vyžaduje `--dry-run`
a zdrojovú DB. Náhľad hodnotí aktuálne súbory, pred publikovaním ešte nezahŕňa novú kópiu.

**Prerušenie:** pri rc≠0, `created=false`, nejasnom výsledku alebo prerušení procesu zastav
nasadenie. Po publikovaní pred potvrdením môže zostať overiteľný súbor bez dokladu. Ledger
ho neprevezme. Pri prerušení rotácie môžu zostať pomocné odkazy. Zastav zapisovače, zachovaj
celý stav aj `.bt-backup-*` a `.bt-retire-*`. Porovnaj s externým archívom. Iba operátor po
preverení zabezpečí úplné sady bez prepisu a odloží zvyšky mimo rotácie do vratnej karantény.
Zopakuj kontroly. Na nasadenie treba nový úspešný `predeploy` po uplynutí limitov; samotný
`verify-latest`, úspešný `status` ani existujúci doklad po chybe rotácie nestačia.

**WAL/SHM:** obyčajné `mode=ro` môže pri historickej WAL hlavičke vytvoriť prázdny WAL a SHM.
Overovač používa `mode=ro&immutable=1`; každý `-wal`, `-shm` aj `-journal` blokuje kontrolu
adresára. Veľkosť sama nestačí. Pri incidente zastav ďalšie prístupy, over vlastníka, typ,
manifest, digest a integritu samostatnej kópie mimo adresára, nulové otvorené deskriptory
a neprítomnosť rámcov či aktívneho indexu. Až po schválení presuň dokázateľne neaktívne
pomocné dvojice do súkromnej vratnej karantény mimo skenovania so zoznamom pôvodných ciest
a odtlačkov. Nezasahuj do DB ani jej živého WAL. Pri neistote zastav postup. Zopakuj obe kontroly.

## Kontá a účtovanie

Pre Fortuna (`fortuna`), Niké (`nike`), Tipos (`tipos`), SYNOTtip (`synottip`),
Stake (`stake`) a Tipsport (`tipsport`) použi samostatné konto, pseudonym, menu,
mierku a revíziu pravidiel. Dolož počiatočný zostatok, porovnaj výpis a až potom
uvoľni účet. `accounts`, `policies` a `control` sú verziované. Nastav denný a
týždenný obrat **oddelene** od rozpočtov straty, limit tiketu, súbežné riziko,
minimum a rezervu hotovosti, vek výpisu, čiastočnú stratu, podiel kapitálu,
rozsah kurzov, prah výnosu, minimum a kroky vkladov. Sleduj vzorku, zmeny a
týždne s prekročením prahu (`report`, `review`, `pause`). Nepreberaj čísla z testov.
Riadená alokácia je len pre EUR; výkaz nesčítava rôzne meny ani mierky.

- C = hotovosť, H = viazané, O = nevyrovnaná istina. Disponibilné C − H nie je
  limit nového tiketu. Kapitál je C + O. Rezervácia ani zamietnutie nie sú obrat.
- Pred ďalšou rezerváciou alebo pokračovaním sa prijatia po opravách a aktívne
  rezervácie čítajú z tej istej aktuálnej transakcie. Aj pri posune hodín späť
  určuje deň obratu čas prijatia; historické výkazy si zachovávajú vlastné `seq`.
- `operations`, `plans`, `tickets`, `holds` a `attempts` oddeľujú zámer, jednu
  externú transakciu a jej výsledok. Skutočné prijatie s referenciou odpíše
  prijatú sumu a vytvorí obrat. Rozhodnutie a pripísanie platby sú rôzne udalosti.
- `payments`, `reviews`, `commands`, `events` a `entries` uchovávajú platby,
  kontroly, výsledky príkazov a audit. Oprava potrebuje pôvodné `seq`, dôvod,
  doklad a náhradu; reverz nemení pôvodnú udalosť. Nevkladaj osobné doklady,
  cookies ani odkazy na reláciu, len typ, referenciu a čas dôkazu.
- Pri `cash`, `adjust` a `credit` patrí `correct.evidence` oprave. Zmenu referencie
  pohybu uveď výslovne v `replacement.evidence`; pôvodná ostáva rezervovaná na účte.
  Každá časť prehry na tikete potrebuje vlastnú referenciu aj pri `reopens_seq`.
  Tú istú referenciu môže zachovať oprava alebo prehratie tej istej časti.
  Pri zmene cieľového kreditu dolož nový doklad.
- Snímka z výpisu vyžaduje jediný účet, platný riadok, zhodnú stávkovku, menu,
  mierku a jednoznačný čas. Ručné pozorovanie bez `row_id` má zdroj `manual`.
  Ak výpis pre rovnaký okamih uvádza rôzne čitateľné zostatky toho istého účtu,
  náhľad vynechá všetky snímky pre tento okamih (`conflicting_balance_snapshots`).
  Aj riadok s chybným kurzom alebo vkladom môže preukázať rozpor, ak má jednoznačný
  pôvod, mierku, menu, čas a zostatok. Sám nemôže potvrdiť zhodu. Pri rozpore
  neuspeje ani ručný výber toho času a staršia nezhoda zostane otvorená.
  Dátum bez času označuje koniec miestneho dňa. Vyžiadaj si presnejší výpis.
  Ak neskorší zápis zmení hotovosť k času zhody vrátane, po celom príkaze sa
  `reconciled_us` vymaže. Znova porovnaj výpis. Budúci čas nikdy nie je čerstvý.
- Pri dvojici stĺpcov `datum_podania` a `datum_uzavretia` sa tiket páruje podľa
  podania bez ohľadu na poradie stĺpcov. Uzavretie nedokazuje vyhodnotenie.
  Ak sa časy líšia, zostatok na tikete nemá jednoznačný čas (`ambiguous_balance_time`)
  a neslúži na potvrdenie ani na určenie rozporu.
- Pri `legacy_confirm` s `basis=settled` je v počiatočnej hotovosti zahrnuté
  pôvodné vyrovnanie tiketu. Jeho doklady určuje pôvodný príkaz a väzby `corrects_seq`
  a `replays_seq`. Ak po `correct` chýba krytie časti prijatej istiny, nový
  verdikt, kredit ani prehratie závislých pohybov ju nesmú doplniť. Príkaz
  vyžadujúci také krytie sa odmietne celý (`409 invalid_transition`).
  Over a oprav priamo chybný doklad. Pôvodnú prehru kvôli rozdeleniu nezmenšuj.
  Ak stará kniha pri novej prehre neodpočítala otvorenú istinu a neskoršia
  oprava zvýšila prijatú sumu, oprava prehry môže zlyhať pre chýbajúce krytie
  a oprava prijatia či pôvodného vyrovnania pri prehratí tej istej prehry.
  Ak žiadne poradie jednotlivých opráv nie je bezpečné alebo pôvod časti nemožno
  doložiť, ponechaj tiket na ručné posúdenie. Chýbajúce krytie nedopĺňaj platbou.
- Plný reverz prehry alebo kreditu vráti do O celú jeho istinu. Pri kredite
  sa z C odpíše čistá platba po poplatku. Nová prehra uberie z O iba svoju
  časť. Pri `void` zostáva istina v O až do doloženého kreditu, ktorý zvýši C
  o čistú platbu a zníži O o istinu. Detail operácie k starému `as_of_seq`
  zachová vtedy zaúčtovanú expozíciu aj pri chybnom rozpise starej knihy.
- `adjust` účtuje rozdiel k `observed_us` výpisu. Musí sedieť s pôvodnou
  nezhodou aj s aktuálnou knihou k tomuto času. Ak sa rozdiel zmenil alebo už
  existuje novšia úprava či zhodný výpis, zopakuj `reconcile` s aktuálnym výpisom.
  Pri rovnakom čase rozhoduje poradie `seq` vrátane náhrad úpravy. Oprava
  zachováva pôvodné `review`, aj keď stornuje celý rozdiel.
- Pri oprave `submitted` alebo `unknown` sa znova spracujú aj neskôr pripojené
  doklady (`record_external`) v pôvodnom poradí, s vlastnými dôkazmi a časmi.
  Prehratie rovnakého prijatia zachová vyriešenú kontrolu podmienok. Operácia
  ostane uzavretá, pokiaľ pri oprave nevznikne spor, neprehrá sa neoverené
  rozhodnutie (`correction_disputed`) alebo sa znova neotvorí vyrovnanie pri
  zmene rozhodnutia. V týchto prípadoch sa uzavretá operácia otvorí na kontrolu
  (`reopened`).
  Zmenený vklad alebo kurz oproti plánu vyžaduje kontrolu. Opakované prijatie
  vráti `seq` aktívneho dokladu. Pri rozpore súm pokusu sa oprava odmietne.
- **Starý nesúlad sa neopraví automaticky.** Vratka vyrovná istinu, obrat ostáva.
  Ak má `unknown` zaúčtovaný obrat, bežné prechody vrátia `409 external_conflict`.
  Ak by sa pri oprave po prijatí prehral ďalší pokus, neistota, zamietnutie
  alebo nepodanie, odmietne sa celá oprava bez zmeny denníka či držby.
- Detail operácie označí `submission_conflict`, ak má neprijatý tiket obrat
  (aj pri `rejected` alebo `not_submitted`) alebo stav odporuje záznamu z v1.
  `resolution_blocked` označí blokovanú revíziu. Nové `resolve_review` pre taký
  tiket či celú operáciu a `close` vrátia `409 invalid_transition` bez zápisu.
  Kritické upozornenie zostane aj bez otvorenej revízie či po staršom uzavretí.
  Druhú nohu možno samostatne doložiť. Ani jej posledná revízia, vylúčenie z v1
  či potvrdenie výpisu neuzavrú spornú operáciu a neuvoľnia jej identitu v Scanneri.
  Pri neistom podaní má prednosť `submission_unknown` alebo `submitting`, inak
  sa pri zápise odvodí `recovery_required`. Rozpor blokuje aj `resume` (409).
  Atribúcia ostane nevyrovnaná. Pri zápise príkazu alebo výpisu zachytí `versions`
  sporné tikety aj pri nezmenenom stave. Staršie `as_of_seq` ich spätne nepreberú.
  Porovnaj audit s dokladmi prijatia a vratky, zaznamenaj `seq` a odovzdaj rozpor
  na ručné účtovné posúdenie. Tiket nepodávaj znova, nemeň denník ani projekciu priamo.
- Pri nevyriešenom tikete z v1 použi po overení dokladov iba `legacy_confirm`
  alebo `legacy_exclude`. Oprava staršieho `unknown` či `submitted` na takomto
  tikete je zablokovaná aj po potvrdení alebo vylúčení (`409 invalid_transition`).
  Pri rozpore postupuj podľa auditu rovnako ako vyššie.
- Výkazy používajú `Europe/Bratislava`, týždeň od pondelka, dátumy `[od, do)`.
  Pri dvojznačnom čase zvoľ posun. Obrat patrí do dátumu prijatia, výsledok do
  vyrovnania: P/L = hrubá platba − poplatok − vyrovnaná istina, ROI = 100 ×
  súčet P/L / súčet vyrovnanej istiny. Pri nulovom menovateli ROI chýba.
  Výber ani vklad nie je herný výsledok. Rozklik výkazu zachová `as_of_seq`.
- Atribúcia zaradí celú operáciu podľa najneskoršieho času platného rozhodnutia
  alebo zaúčtovaného pohybu vyrovnania k `as_of_seq`. Zmena výsledku ponechá
  v knihe pôvodné pripísanie či automatickú prehru aj všetky odpisy vrátane
  odpisu s nulovou zmenou hotovosti. Pri `correct` platia časy náhrad.
  Odpis patrí do dňa `debited_us`, verdikt do `decided_us`. Čiastočný odpis
  najprv oprav cez `correct` podľa konečného dokladu, potom vyrieš `reopen_partial`.
  Samotné uzavretie kontroly nestačí na `close`. Kým je oprava sporná, výsledok
  aj rozklad chýbajú a operácia sa počíta medzi nevyrovnané. Pri stránkovaní
  zachovaj filtre aj `as_of_seq` z prvej strany, aby stav, plán a otvorené
  kontroly patrili k tej istej chvíli.
- Pri oprave prijatia cez `correct` môže aj pri nulovom `open_cost` chýbať časť
  vyrovnania. `close` je dostupný až po vyrovnaní celej aktuálne prijatej istiny
  na každom tikete, pripísaní čakajúcich platieb a vyriešení kontrol a rezervácií.
  Pri nesúlade vráti nový `close` chybu `409 invalid_transition`. Dolož postupne
  aj príslušné opravy rozhodnutí alebo platieb. Staršie uzavretie ostáva v audite.

## Ručný postup a neistý výsledok

Vyhodnoť kartu, zvoľ kontá a rozpočet, skontroluj poradie, viažuce limity,
minimum pri dokončení a stratu po každej čiastočnej kombinácii. Rezerváciu
potvrď samostatne. Každý pripravený riadok over podľa účtu, zápasu, trhu,
výberu, kurzu a vkladu. `intent` uloží jednorazový zámer; **iba vlastník**
môže na stránke stávkovky vykonať finančný úkon. Zaznamenaj klik a skutočný
verdikt oddelene. Pri chýbajúcom dôkaze zvoľ **Výsledok nepoznám**, skontroluj
históriu stávkovky a výpis. Pokus neopakuj. Po páde pokračuj z Operácií.

Prijatý kurz ani suma sa nepreceňujú. Každá ďalšia noha potrebuje čerstvý
Scanner aj Inspector, presnú identitu a pravidlá, aktuálne limity, nový výpočet
s prijatými sumami a samostatný súhlas. Pri strate dôkazu zostáva riziko, nie
povolenie. Simulátor nemení financie. Žiadna zo šiestich stávkoviek nemá
predpokladané právo na storno, refund ani odkup. Zaeviduj len skutočný výsledok
a zvlášť zaplatenú časť. Externý doklad možno doplniť aj pri zastavenom zbere.

## HTTP v2

Všetky cesty pod `/api/bettracker/v2` vyžadujú presný Host a jeden
`Authorization: Bearer …`. POST navyše rovnaký Origin, `application/json`,
jednu dĺžku, najviac 64 KiB, bez query. GET nič nespúšťa.

| Cesta | Účel |
|---|---|
| `GET /overview` | Kontá, limity, brzda, nevyriešené riziká, `last_seq` |
| `GET /operations`, `GET /tickets` | Detail `id` alebo strany `limit` (50, max. 200), `cursor`, `as_of_seq`; tikety aj `basis=accepted/rejected/decision/credited` a `credit_pending` |
| `GET /report` | `period=day/week/month`, `from`, `to`, `account`, `book`, `currency` |
| `GET /attribution` | Očakávaný a dosiahnutý výsledok operácií: `op`, `account`, `book`, `from`, `to`, `limit`, `cursor`, `as_of_seq` |
| `GET /audit` | Udalosti a položky, filter `op` alebo `ticket` |
| `GET /command?request_id=…` | Zistenie výsledku po strate odpovede; nevydáva nový pokyn |
| `POST /command` | Jediný zápis: `request_id` (UUIDv4), `action`, `confirmed:true`, `expected`, `data` |

`expected` obsahuje revíziu `control` a podľa akcie `op`, `ticket`, `accounts`
(mapa ID na verzie). Sumy sú celé najmenšie jednotky, časy UTC v mikrosekundách,
kurzy desatinné reťazce. Uzavretý slovník akcií a dát je v
`surebet/inspector/redesign/bettracker_commands.py`. Rovnaké ID a telo vrátia
uložený výsledok, zmenené telo alebo neaktuálna verzia znamená konflikt 409.
Pri výpadku over príkaz cez GET a stav knihy; neopakuj okno ani podanie.

Pri stránkovaní posielaj s `cursor` aj pôvodné `as_of_seq`. Tiket uvádza svoju
verziu (`version`) aj verziu operácie (`op_version`) k tejto sekvencii.
Verziu tiketu mení až udalosť `versions`; dovtedy je 0, pri `legacy_import` 1.
Aj zmena iného tiketu tej istej operácie môže spôsobiť konflikt 409 pri zápise
so starou hodnotou `expected.op`. Vtedy načítaj aktuálny stav a zmenu znova posúď.

## STOP, obnova a návrat verzie

`stop` ruší oprávnenia, nie otvorené tikety, držby ani okná stávkoviek. Nezávisí
od guardu. Po reštarte sa neukončený zámer/pokus označí ako neznámy. Skontroluj
aj odkryté riadky. Jediný writer drží `flock`; ďalší ani poškodená kniha nesmú
založiť novú evidenciu. Záloha vzniká cez SQLite backup so súborom `.sha256`.

Pri strate knihy odstav writer. Použi `schema.restore(zaloha_v2, novy_ciel)`
s pôvodným sprievodným súborom; kontroluje sa integrita, väzby, digest aj `last_seq`.
Obnova začína `stopped=1`, `restore_pending=1`. Všetky účty znovu porovnaj
s výpismi od posledného overeného času, doplň chýbajúce fakty a uzavri rozdiely
aj neisté podania. Denná záloha negarantuje posledné zápisy. `resume` vyžaduje
samostatné rozhodnutie s dôvodom; neobnovuje staré pokyny. Pri návrate na starý
Inspector vypni finančné trasy a zachovaj celú v2 aj s novými faktmi. **Neotváraj
v1 ako aktuálnu osobnú knihu.**

### Ručný import relácie: offline prechod a návrat

Pred prechodom zastav import aj všetkých zapisovateľov do PilotStore. Over spoločný
bod obnovy PilotStore a žurnálu v2 vrátane SQLite sidecarov a pôvodných rezervácií.
Na izolovanej kópii over otvorenie staršej schémy: pribudne `pilot_sync_evidence_v1`
a tri triggery. História ani epocha nesmú založiť oprávnenie. Po otvorení, obnove
alebo zmene verzie treba nové overené čítanie v tej istej inštancii.

Používaj iba spoločne overené verzie Inspectora, zapisovateľov a zdrojov pozorovaní.
Staré čítanie bez SQL triggery nezachytia a starý Inspector môže ochranu obísť.
Pri návrate nechaj import zablokovaný, odstav dotknuté procesy a over obe databázy
spolu. Zachovaj novšie príkazy aj otvorené rezervácie. Pri neistom výsledku over
pôvodný príkaz v žurnále; neobnovuj jednostranne staršiu kópiu a neopakuj zápis
s novým časom. Pri chýbajúcej ochrane alebo nejasnej zhode zostaň odstavený.

### Hranica budúceho AUTO (nie je implementované ani zapínateľné)

Budúci oddelený vykonávateľ by musel garantovať `submit_once(intent_id, signed_permit)`
s výsledkom `accepted/rejected/unknown` a `lookup(intent_id)` s výsledkom
`definitive_receipt/pending/unknown`. Žiadne napojenie na hosťovský Chrome. Nutný
je nový mandát, bezpečnostná revízia, podpora idempotencie a dohľadania podľa ID
u poskytovateľa, kontrola oprávnenosti účtu a podmienok. Jednorazový podpísaný
súhlas musí viazať účet, operáciu, plán, poradie, čas, maximum vkladu a straty,
minimum kurzu a ID. Pred každou nohou overiť odvolanie, STOP, limity a dôkazy.
Jediný vykonávateľ by ukladal zámer pred pokusom a auditoval rozhodnutie aj
výsledok. Zmena parametrov, nejasnosť, prevzatie vlastníkom či STOP rušia nevykonané
povolenia. Náhrada, storno, refund, odkup a navýšenie sumy vyžadujú nový súhlas.
Po páde len dohľadať. Po obnove zmeniť generáciu podpisu mimo DB;
staré oprávnenia zostanú neplatné. V MANUAL žiadny taký kľúč ani prepínač nie je.

---

# Pôvodný kontrakt v1 (redesign, len pred prechodom)

BetTracker eviduje ručne prijaté stávky. Neodosiela stávky, nevolá stávkovky a nevyhodnocuje výsledky automaticky.

## Režimy

- **Osobný (`meta.mode = "tracker"`)**: loopback server použije `AppState(data_dir, None, seed=False, scanner_state_path=path, legacy_path=...)`. `path` je dôveryhodná lokálna cesta k PRE-MATCH Scanner `state.json` z konfigurácie operátora, nikdy z HTTP tela. Každý prvý zápis číta nanovo jediný bežný súbor (limit 16 MiB, bez symlinkov, cache, SSH a HTTP) a premietne iba finálne `surebets`. Chýbajúci či neplatný súbor neumožní prvý zápis. Dáta `tracker.sqlite3` ulož do perzistentného súkromného adresára. Starý `tracker.json` sa migruje iba pri explicitnom `legacy_path`; nezmení sa.
- **Demo (`meta.mode = "mock"`)**: syntetické príležitosti a samostatná `tracker-demo.sqlite3`; simulačný `allow_overdraw` sa mimo dema neuplatní.
- **`--upstream` (`meta.mode = "upstream"`)**: existujúci read-only náhľad. Nevytvorí ledger ani review súbor, BetTracker trasy a POST/PUT vrátia `403 read_only`. Zachovať existujúci allowlist a read-only `GET /api/app/current`; nikdy neproxyovať `GET /api/arb`.

Osobný režim CLI: `python -m surebet.inspector.redesign --scanner-state-path /cesta/ku/state.json --data-dir /sukromny/adresar`. Nepoužíva `--upstream`, nevytvára demo tikety a neimportuje JSON automaticky. Bez výslovného adresára sa nespustí.

Osobný `GET /api/app/current` a zápis zdieľajú Scanner-final validáciu. Pri prvom zápise musí kľúč označovať presne jeden riadok aj pred vyradením expirovaných kandidátov a musí súhlasiť pôvodný, nezaokrúhlený `first_seen`. `canonical_market` pochádza zo Scanneru, nie z titulku ani z odvodenia z kľúča. Server si sám overí termíny platnosti, verifikáciu zhody/vyhodnotenia, natívne výbery a presný kurz. Prijaté vklady prepočíta existujúcim enginom. UI nikdy nepoužíva archivovaný riadok ako dôkaz prvého zápisu.

## Trasy

| Trasa | Vstup a úspešná odpoveď |
|---|---|
| `GET /api/app/balances` | `{balances, log}`; stávkovka má `balance_eur`, `reserved_eur`, `available_eur`, `updated_at`. `log` je audit vrátane zmien rezervácie, sumy a zostatku po zmene. |
| `PUT /api/app/balances/<book>` | `{available_eur, note?}` → `{balances, log}`. Operátor nastavuje **dostupnú**, nie celkovú sumu; rezervácie zostávajú zachované. |
| `POST /api/app/bets` | `{client_request_id, stakes_eur, opportunity, calc?}` → `201 {bet, balances, duplicate:false}`. `balances` je priamo mapa podľa kľúča stávkovky. |
| `GET /api/app/bets` | `{bets, total}`; `total` pred stránkovaním. Najnovší záznam prvý. |
| `GET /api/app/bets/stats` | `{timezone, as_of, total, last_30_days, daily, weekly, monthly}`. |
| `POST /api/app/bets/<id>/settle` | `{confirmed:true, legs:["lost", {"result":"won", "actual_payout_eur":21.68}]}` → `{bet, balances}`. Výsledky sú v poradí uložených nôh. |
| `POST /api/app/bets/<id>/cancel` | `{reason?}` → `{bet, balances}`. Len uvoľní rezerváciu; nie je to refund ani vyhodnotený tiket. |

Mutácie vyžadujú JSON objekt a rovnaký `Origin`/`Host`. Pri `POST /api/app/bets` je `opportunity` objekt `{key, episode, market, start, legs, raw}`. `episode` je pôvodný `first_seen`; `market` zobrazený názov; `start` pôvodný čas zápasu; `legs` obsahujú `bookmaker`, `outcome`, `price` v poradí vkladov; `raw` je zobrazený Scanner riadok vrátane plných natívnych `source`, `fixture`, `market_id`, `selection_id`, `trace`, `price` na každej nohe. Tieto polia sú očakávania používateľa, nie dôkaz. `calc` je voliteľná kontrola UI výpočtu.

**Retry:** po neistej HTTP odpovedi pošli úplne rovnaké telo s rovnakým `client_request_id`; `200 duplicate:true` nečíta Scanner ani znova nerezervuje. Zmena tela pod už uloženým ID je `409 idempotency_conflict`. Nový úmysel = nové ID. Iný natívny výber alebo kurz = `409 opportunity_changed`; chýbajúci/expirujúci dôkaz = `422 not_actionable`; nedostatok prostriedkov = `422 insufficient_balance` s `shortfalls[]` (`book`, `needed_eur`, `available_eur`). Aktívny či vyhodnotený záznam tej istej epizódy je `409 already_tracked`.

**Vyhodnotenie:** `won|lost|void`; `refunded` sa normalizuje na `void`. Pri `won` je predvolená uložená výplata enginu; operátor môže výslovne zadať skutočnú hrubú výplatu vrátane vkladu, v presných centoch. Pri `lost` je výplata nulová, pri `void` presne vklad. `actual_payout_eur` zostáva pri čakajúcej nohe `null`. Tiket má výsledok `void` iba ak sú všetky nohy `void`, inak `won|lost|even` podľa čistého výsledku. Opakované rovnaké výsledky a efektívne výplaty nemenia účty; iný settlement už spracovaného tiketu je `409`. Pôvodný kurz, vklad a očakávaná výplata sa nezmenia.

**História:** `status=pending|settled|cancelled`, `result=won|lost|void|refunded|even` (`refunded` = `void`), `book=<slug>`, `sport=<slug>`, `q=<text>`, `from=<epoch>` (vrátane), `to=<epoch>` (bez samotnej hranice), `offset=<n>`, `limit=<1..500>`; časový filter používa `created_at`. Bez `limit` vráti celý výsledok. Chybný filter → `400 invalid_query`.

**Štatistiky:** iba `settled`, podľa `settled_at` v UTC. Položka má `settled_count`, `stake_eur`, `profit_eur`, `roi_pct`; obdobia majú `start_date` (týždeň začína v pondelok). `last_30_days` je posledných 30 × 24 hodín. ROI = 100 × realizovaný zisk / súčet vkladov vyhodnotených tiketov (vrátane void), na 0,01 p. b. (`ROUND_HALF_UP`), pri nulovom obrate `null`.

## Integrácia a testy

`feat/bettracker-ledger-20261209` je jediný zdroj `bettracker_store.py`/migrácie. Z `feat/persistent-bettracker` použiť HTTP dispatch, test a zmeny zapojenia v `server.py`; pri integrácii zachovať upstream transport, bezpečný allowlist a Scanner reader vetvy `design/app-redesign-20261209`. WIP úložisko z HTTP worktree neintegrovať. ARCH nastaví `scanner_state_path` iba na lokálny Scanner súbor; nepoužiť vzdialený `SnapshotReader` ani s `ttl=0`.

Osobné UI načítava `/api/app/current`, nie demo `/api/app/arb`. Posiela pôvodný `first_seen` (nie `active_since`) a pre prípad neistého výsledku drží nemenné telo a ID zápisu. Mutácie patria iba do režimu `tracker`/`mock`; pri `upstream` UI nevolá stávkové zostatky ani zápisy. Pri vyhodnotení zobrazuje uloženú výplatu enginu, nie lokálne zaokrúhlený odhad.

Pri vypnutí modulu zachovaj SQLite súbor. Návrat k pôvodnému JSON writeru po nových SQLite zápisoch nie je bezstratový, hoci migrácia pôvodný JSON nemení.

Po integrácii spusti offline `python -m surebet.inspector.redesign.tests_bettracker_http` a `python -m surebet.inspector.redesign.tests_bettracker`. HTTP test štartuje skutočný loopback server a používa atomicky nahrádzaný testovací Scanner súbor aj dočasnú SQLite databázu.
