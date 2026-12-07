# Overená identita zápasu

Scanner a Inspector zbierajú natívnu ponuku bez nového filtra zberu. Publikujú len príležitosti, pri ktorých sa dajú všetky nohy doložiť ku konkrétnej inštancii zápasu. Staré fuzzy párovanie, aliasy a prepojenia zo starého registra už neautorizujú publikovanie. `MATCH_V2` ani `MATCH_TIER3` neprepínajú aktívnu cestu späť.

## Čo je dôkaz

`identity.fixture_evidence` spája presný šport, fázu, čas a dvojicu účastníkov vrátane triedy tímu. Smer `same`/`swapped` vyplýva z poradia identít, nie z kurzu či podobnosti. Pri dvojiciach sa porovnávajú obaja hráči na každej strane. Normalizácia mena zachováva interpunkciu, diakritiku a označenie družstva. Skratky a transliterácie, ktoré sa takto nezhodujú, vyžadujú overenú väzbu. Rovnaký čas alebo súťaž samy osebe nestačia.

Vo futbale (`soccer`) je `Bodø/Glimt` jeden účastník. Lomka aj poradie častí mena zostávajú v podpise a v indexe hlavičiek na kontrolu konfliktov. Nejde o alias: pri vypnutom `anchor_bridge` samotné spoločné Sportradar ID nepotvrdí odlišný zápis `B.Glimt`. Pri tenisovej, stolnotenisovej a bedmintonovej štvorhre lomka naďalej oddeľuje partnerov; ich poradie v dvojici nerozhoduje.

Skupina potrebuje jeden spoločný dôkaz pre všetkých členov:

- Dôveryhodná externá kotva a zhodné identity oboch účastníkov. Pri kotve možno použiť aj presné natívne mená, ak sa zhodujú na oboch stranách. Zabudovaný Sportradar platí len pre zdokumentované prúdy FortunaSK a Tipos; ďalšie menné priestory alebo jednotlivé prepojenia patria do registra.
- Alebo tá istá overená súťaž a obaja účastníci výslovne overení v každom natívnom prúde.

`Fixture.participant_ids` je voliteľná dvojica v poradí **natívne HOME, AWAY**, s prázdnou stranou pri čiastočnom doklade. Typ väzby `participant_id` overuje konkrétne ID iba pre jednu stávkovku, prúd a šport. Zhoda samotných čísel, názov ani pozícia v poli nestačia. Ak overené meno a overené ID ukazujú na rôznych účastníkov, zápas neposkytne kurz ani sprostredkovanú väzbu. Pre štvorhru samotné ID páru nenahrádza jednotlivých hráčov. Neplatný externý identifikátor (napr. JSON `null`) nevytvorí textovú kotvu. Zápas aj trhy zostávajú v natívnych dátach.

Člen bez vlastného dôkazu sa do skupiny nikdy nepridá a ostane samostatný, ale jeho tvrdenia sa kontrolujú: sporový ref, iná overená súťaž, krajina, skóre alebo druhá hlavička tej istej stávkovky skupinu zablokuje. Autorizuje sa len koalícia, ktorá má vlastný spoločný dôkaz; tranzitívna hrana cez člena bez dôkazu nestačí.

Rozporný čas, účastníci, známa trieda družstva, krajina, súťaž, externé ID, živé skóre či platný zákaz páru zhodu blokujú. Nezlučiteľný kandidát s tou istou kotvou, viaceré natívne zápasy jednej stávkovky v tej istej inštancii a skupina bez spoločného dôkazu sa nepotvrdia. Fuzzy kandidáti sú diagnostika, nie zoskupenia kurzov. Čas musí byť presný: zaokrúhlený alebo posunutý čas môže znížiť pokrytie, aj keď ide o ten istý zápas.

## Register a revokácia

Pred prvým povolením publikovania inicializuj oddelenú kópiu registra. Scanner aj Inspector musia mať `MATCH_STORE_FILE` nastavený na ten istý SQLite súbor. Nasadzované jednotky majú spoločný adresár `StateDirectory`; skontroluj nadradené drop-iny a `EnvironmentFile`. Bez dostupnej aktuálnej schémy sa nepáruje na publikovanie. Prázdny register nie je import starých aliasov: bez už auditovanej externej kotvy pokrytie môže byť nulové.

```sh
python -m surebet.identity_registry_cli --store ./match_registry.sqlite3 init
python -m surebet.identity_registry_cli --store ./match_registry.sqlite3 show
python -m surebet.identity_registry_cli --store ./match_registry.sqlite3 candidates
```

Väzbu zapisuj až po nezávislom overení (napr. natívne doklady zdroja a autoritatívny rozpis súťaže), nie na základe doterajšieho tipu. Kľúč obsahuje druh, presnú stávkovku, presný prúd, šport a natívne ID alebo pozorované meno normalizované cez `identity.exact_name`. Pre súťaž bez natívneho ID je kľúč `name:` + normalizovaný natívny názov. Pri externých ID je kľúč menný priestor alebo `namespace:id` pre jednotlivú kotvu. Príklad s fiktívnymi hodnotami:

```sh
python -m surebet.identity_registry_cli --store ./match_registry.sqlite3 verify --kind participant --bookmaker ExampleSK --source prematch --sport soccer --native 'alfa fc' --canonical 'club:alfa' --author operator --provenance 'kontrola natívneho prúdu a súpisky' --authority 'ligový register' --source-record 'doc:kontrola-42' --origin 'ExampleSK natívny rozpis' --origin 'liga súpiska' --subject 'seniorské A družstvo klubu Alfa'
python -m surebet.identity_registry_cli --store ./match_registry.sqlite3 revoke --kind participant --bookmaker ExampleSK --source prematch --sport soccer --native 'alfa fc' --author operator --reason 'zamenené družstvo'
```

### Dávkový import (bootstrap)

Hromadný zápis je prísny insert alebo presný no-op (`inserted`/`unchanged`); nikdy neaktualizuje, neprepíše ani nevzkriesi existujúce overenie. Akýkoľvek konflikt (`conflict`/`revoked`) zruší celý import bez zápisu aj bez auditu. Import vyžaduje existujúci register s aktuálnou schémou: sám nemigruje, nezakladá súbor, neobnovuje zo zálohy a nerieši recovery marker. `--dry-run` je výhradne čítací (na WAL registri môže SQLite vytvoriť `-wal`/`-shm`, obsah registra sa nemení) a je to stav v čase náhľadu; záväzná je až zápisová transakcia. Formát (schema 1):

```json
{"schema": 1, "author": "operator", "entries": [
  {"kind": "participant", "bookmaker": "ExampleSK", "source": "prematch", "sport": "soccer",
   "native": "alfa fc", "canonical": "club:alfa", "provenance": "kontrola prúdu a súpisky",
   "confidence": 1.0, "valid_until": null,
   "lineage": {"authority": "ligový register", "source_record": "doc:kontrola-42",
               "origins": ["ExampleSK natívny rozpis", "liga súpiska"],
               "subject": "seniorské A družstvo klubu Alfa", "attested_by": "operator"}}]}
```

`lineage` je povinný: nezávislá autorita, reprodukovateľný záznam, aspoň dva **rôzne pomenované** zdroje, predmet a `attested_by` zhodné s autorom. URL ani dva odkazy nie sú dva nezávislé zdroje; `origins` nesmú byť odvodené (predpony `candidate:`, `feed:`, `fuzzy:`, `legacy:`, `alias:` a pod.). Nezávislosť sa zaznamenáva, neoveruje sa kryptograficky. `verified_at` sa importovať nedá – vždy ho určí čas zápisu, takže dávka nemôže tvrdiť retroaktívnu autoritu. `valid_until` musí byť konečný čas v budúcnosti; `NaN`/`inf` sa odmieta (v SQLite by sa viazal ako NULL = večná platnosť). `participant_id` (presné natívne ID účastníka) má rovnakú validáciu; z mena sa neodvodzuje a medzi stávkovkami sa nespája surové ID.

Jednorazové `verify` je samostatný krok operátora. Presná zhoda = `unchanged`; iný pôvod/platnosť = `updated` (re-attestácia, audit `refresh`); iný canonical vyžaduje `--replace`; revokovaný riadok `--revive`; odstránenie expirácie `--replace`. Ak platia obe, treba oba kroky. Prepisovaný riadok ostáva v audit logu vrátane predošlého `canonical`, `valid_until` a `lineage`; revízia registra sa mení pri každej zmene okrem `unchanged`. Kódy návratu: 0 úspech, 1 konflikt/revokovaný stav, 2 neplatný vstup alebo nedostupný register.

### Automatická koroborácia dávky

`corroborate` porovnáva priame tvrdenia z **vopred schválených** nezávislých dokladov. `candidates` je fronta na vyhľadanie dokladov, nie vstup importu. Jeden operátor schvaľuje pôvod a nemenný manifest celej dávky, nie každú zhodu zvlášť. Viazanie je `natívna identita → canonical` v scope stávkovky, prúdu a športu; pri 100 knihách netreba tabuľku pre každý pár kníh. Raz doložený účastník a súťaž sa používajú aj pri ďalších zápasoch. Rovnaký upstream, reseller, repríza či iný transport sa deklarujú ako **ten istý** `origin`.

Manifest schémy 1 má kľúče `schema`, `author`, `sources`. Každý zdroj (1–8 na dávku, ľubovoľný počet jeho tvrdení) má relatívny `path`, presný `sha256`, `origin` nezávislého pôvodcu a `record` prvotného dokladu. Súbor zdroja je `{"schema":1,"record":"doc:…","claims":[…]}`. Každé tvrdenie má `kind`, `bookmaker`, `source`, `sport`, `native`, `canonical`, `valid_until` ako pri `import`; ostatný audit doplní príkaz. `record` musí byť rovnaký pre všetky reprezentácie toho istého prvotného dokladu, nie nová hodnota na každý export. Odkazy na archivované primárne doklady a spôsob ich transformácie archivuj spolu s manifestom. Hash nezávislosť ani pravdivosť **nepotvrdzuje**; tie sa posudzujú pri schvaľovaní pôvodu. Neopravuj hash po zlyhaní bez opätovnej kontroly obsahu.

Importuje sa len presné zhodné tvrdenie aspoň dvoch nezávislých pôvodcov, s najkratšou platnosťou. `pending` je počet tvrdení bez dvojice; nevzniká z nich aktívne overenie. Rozporný canonical zruší dávku. Opakovaný import nezmeneného manifestu je no-op; revokáciu neobíde ani platný starý manifest. Pre externé mapy použi jednotlivý `namespace:id`, kým nie je samostatne auditovaný celý priestor a presný prúd. Rozpis s posunom času nemožno importovať ako alias účastníka ani obísť externou kotvou.

Na čistej lokálnej kópii:

```sh
REGISTRY_DIR=$(mktemp -d)
REGISTRY="$REGISTRY_DIR/match_registry.sqlite3"
MANIFEST=/absolutna/cesta/schvalene-dokazy.json
APPROVED_SHA256='<hash z nezávislého schválenia>'
python -m surebet.identity_registry_cli --store "$REGISTRY" init
python -m surebet.identity_registry_cli --store "$REGISTRY" corroborate "$MANIFEST" --sha256 "$APPROVED_SHA256" --dry-run
python -m surebet.identity_registry_cli --store "$REGISTRY" corroborate "$MANIFEST" --sha256 "$APPROVED_SHA256"
python -m surebet.identity_registry_cli --store "$REGISTRY" show
```

Pred povolením publikovania prehraj retainovaný export s týmto registrom, over konflikty, revokácie, orientáciu a vybrané natívne nohy. Pre existujúci register začni konzistentným SQLite backupom, nie prázdnou náhradou: zachovaj zákazy, tombstony a karanténu obnovy. Žiadny prevádzkový časovač nepovyšuje návrhy. Automatický prírastok bez manuálneho schvaľovania aliasov potrebuje dodávku schválených nezávislých dokladov; súčasné cenové prúdy ju pre Niké ani Stake nedokladajú.

Návrhy vznikajú len z nezávislej externej kotvy a existujúcej overenej väzby; nikdy sa automaticky nepovýšia. Revokácia zanechá neaktívny záznam, expirácie a zmeny prechádzajú do čítanej verzie dôkazu. Prepisovaný riadok ostáva v audit logu ako samostatný neo-rezaný `supersede` JSON záznam s presným before/after (vrátane `lineage`, `revoke_reason` a `canonical`); ľudský súhrn je krátky a môže sa orezať. Pri obnove poškodenej databázy ostáva publikovanie zablokované a `show`, verify, import aj náhľady vracajú nedostupnosť. Výnimkou je auditovaná `revoke`: počas karantény obnoveného registra ju možno použiť na reaplikáciu novšej revokácie, ktorú záloha neobsahuje; marker sa pritom nezruší. Register medzi tým čítaj z transakčne konzistentnej kópie/zálohy, nie cez panel. Pred `ack-recovery` porovnaj obnovený register s poslednými dôkazmi, reaplikuj chýbajúce revokácie a až potom potvrď obnovu; stará záloha novšie revokácie neobsahuje. Neupravuj SQLite tabuľky ani marker ručne.

Snímka je aktuálny stav, nie as-of história: `verified_at` do `active` nevstupuje, `show --now` simuluje len vypršanie platnosti pre diagnostiku a rozhodnutia používajú reálny čas. Starý, čiastočný, poškodený, novší alebo markerom blokovaný register je `unavailable` – nikdy ticho prázdny register. Migrácia (aj rebuild tabuliek pre nové druhy väzby) prebieha len v `init`: jedna transakcia, denná záloha a súbežní inicializátori sa serializujú zápisovým zámkom s opätovným čítaním `user_version`. CLI mimo `init` (verify, revoke, import, náhľady) otvára register `mode=rw`/`mode=ro` len s presnou schémou a štruktúrou; do starej schémy nezapisuje. Scanner pri štarte legacy register ešte migruje (existujúce správanie), preto po upgrade najprv `init`. Súbor registra medzi kontrolou a transakciou nevymieňaj a zálohuj cez SQLite backup API, nie `mv`/`cp` počas WAL.

## Publikovanie a životný cyklus

`publication.validate` znovu odvodí skupinový dôkaz a overí presný objekt vybraného kurzu. V aktuálnom lokálnom úložisku skontroluje autoritu zdroja, epochu/spojitosť, natívne ID zápasu, trhu a výberu, orientáciu, rolu účastníka, význam trhu, dostupnosť a čerstvosť. Kontroly nôh a konkurenčných hlavičiek patria do jedného konzistentného čítania. Telegram opakuje kontrolu pred každým pokusom o odoslanie, vrátane fallbacku po neúspešnej úprave. Inspector aktívne tipy kontroluje aj pri čítaní API. Panel, ktorý má iba súbor posledného skenu, nezobrazuje jeho riadky ako aktuálne použiteľné.

Ak hlavičku a trh dodávajú rôzne prúdy, kontroluje sa aj natívna hlavička **skutočného nosiča kurzu**. Všetky vybrané nohy a dôkaz skupiny musia mať aspoň jeden spoločný doklad; dva neprekrývajúce sa doklady nestačia. Kratšia platnosť väzby nosiča skracuje aj platnosť tipu.

Opakované použitie nie je povolenie. Cache patrí nemennej mape overených záznamov pre `(stávkovka, prúd, šport)`; obsahuje len odvodený podpis z hodnotových polí hlavičky. Zmena sadzby, autority trhu, času, zákazu páru alebo iného člena sa nedá obísť zásahom do tejto cache. Index súbežných zápasov hľadá natívne podoby nevyhnutného účastníka (aj registrované aliasy, ID a tombstony), **plus** všetky relevantné externé ID a zrkadlá natívneho zápasu bez ohľadu na názov. Pred publikovaním sa znovu kontroluje aktuálny zdroj aj vybraná noha. Inspector pri výpadku API alebo uplynutí lehoty skryje vklad a externý odkaz aj v už načítanej karte.

Doplnené identitné polia `identity_extra_refs` (`sport`, `namespace`, `id`) a `identity_extra_headers` sú **iba veto**. Snapshot aj delta ich prenášajú ako voliteľné polia `surebet-odds/1`. Ich zmena invaliduje kontinuitu a príslušnú cache; vstupujú aj do indexu konkurentov pri publikovaní, vrátane neúplných hlavičiek. Nikdy nevytvoria kladný dôkaz. Nepriraďované natívne ID účastníkov v `extra` sú diagnostika, nie dôkaz.

Identita nie je vyhodnotenie trhu. Pravidlá `SETTLEMENT_ENFORCED` a klasifikácia scannera sa nemenia; neoverené vyhodnotenie má vlastné označenie aj mimo vynútených rozsahov. Inspector pri neoverenom vyhodnotení zobrazuje matematickú príležitosť bez vkladov a odkazov na stávku. Historické súbory sa neprepisujú ani nepoužívajú ako dôkaz. Starý Telegram tip neobnoví zmena vkladu. Nový kľúč príležitosti závisí od inštancie a vybratých natívnych nôh, nie od ďalšej zúčastnenej stávkovky. Nový reálny výber alebo zmena dokladu si stále môže vyžiadať nový výpočet.

## Overenie a integrácia

```sh
python -m surebet.tests
python -m surebet.verified_registry_tests
python -m surebet.verified_identity_tests
python -m surebet.verified_identity_bench
```

Register a jeho zápisové cesty pokrýva `verified_registry_tests`: konflikty a rollback dávky, revokáciu a samostatné `--replace`/`--revive`, idempotenciu, echo/URL pôvod, `NaN` expiráciu, migráciu starej schémy, read-only dry-run bez zmeny registra a `ack-recovery`.

Regresia prehráva presné normalizované natívne identifikátory incidentu Niké/Fortuna. Očakávané dvojice a vlastníctvo trhov sú definované nezávisle od resolvera. Korpus nie je odhad produkčnej chybovosti ani úplnosti. Autorita sa týka toho, čo máme potvrdené v lokálnom stave; po odoslaní nie je možné garantovať stav bookmakerov alebo akceptáciu tiketu.

Historické údaje pre pôvodnú implementáciu `2f2015ac` (nie výsledky tejto vetvy): 14 TP, 0 FP a 14 FN na porovnateľných 29 prípadoch; starší legacy 26/10/2. Meranie 0,80 s legacy a 3,34 s overená plná cesta používalo kumulatívny vrchol RSS. Nové čísla sa musia porovnávať rovnakým nástrojom a na rovnakej množine; počet všetkých ponúkaných udalostí nie je menovateľ recall.

### Integrácia s adaptívnym zberom a kvalitou Inspectora (až po schválení)

1. Znovu zisti skutočné SHA produkčného vydania a spoločný základ: kontrolované vetvy `2f2015ac` a `53342a86` majú predka `1ed4c949`. Vytvor **tretiu** integračnú vetvu; nenahrádzaj žiadny živý worktree. Obe vetvy sa dotýkajú `inspector/hub.py`, `inspector/static/app.js`, oboch hlavných jednotiek a dokumentácie. Pri ručnom zlúčení zachovaj z adaptívnej vetvy `ops-file`, metriky `rates`, `odds_freshness` a nastavenia limitov; z identity konzistentné snímky, pôvod nôh, overený register a lokálne vypršanie. Telemetria nie je dôkazom identity.
2. Urob transakčne konzistentnú zálohu existujúceho registra (SQLite backup, nie `cp` samotného DB počas aktívneho WAL). Pracuj na kópii, explicitný `init`, kontrola zákazu párov, revokácií a markeru obnovy; až potom kontrolovaný import. Legacy aliasy, automatické návrhy a staré výsledky sa neprenášajú ako potvrdenia. Formát identifikátora príležitosti teraz jednoznačne kóduje aj prúd a oddeľovače v natívnych ID. Starú históriu neprepisovať ani nepoužiť na povolenie opätovnej správy.
3. Na izolovanej zloženej vetve prehraj `python -m surebet.tests` na 3.11 aj 3.14, zaznamenaný incident a Fortuna integration gate. Prejdi PREMATCH/LIVE, odstránenie a návrat v jednej exportnej delte, zmenu vlastníka, časové vypršanie bez aktualizácie, odvolanie väzby počas retry aj Inspector cez HTTP. Zachovaj `surebet-odds/1`, poradie odstránenie → nová verzia a voliteľné polia. Starý producent nemusí sprostredkovať ID účastníkov ani skrytú diskontinuitu; žiadna inferencia z jeho absencie. Pri postupnom nasadení neaktivuj publikovanie pred overením celej trasy producent → čitateľ.
4. Pred povolením odosielania potvrď, že **efektívne** prostredie scannera aj Inspectora ukazuje na rovnaký `MATCH_STORE_FILE=/var/lib/surebet-server/identity/match_registry.sqlite3` a správne práva `StateDirectory`. `EnvironmentFile` a lokálne drop-iny môžu zmeniť hodnoty z jednotky. Porovnaj počty a dôvody abstencie na pasívnych exportoch; over náhodnú vzorku proti natívnym dokladom. Nezapínaj `MATCH_TIER3` ani nezvyšuj limity zberu kvôli pokrytiu.
5. Schválenie prevádzky, záloha, verzovaný návrat a reštarty sú samostatný krok. Pri zlyhaní identity najprv zastav publikovanie; nevracaj sa k akčnému fuzzy výstupu. Obnova registra bez novších revokácií nie je bezpečný rollback.

Pre súčasnú vetvu zahrň do skúšky **obe** samostatné revízie `53342a86c5230f126e6cd07e265ec3462d2ff71b` a `18da13ee172b09b6902df9e8a62c90ef04f859a7`. V Niké skombinuj plánovanie zberu s novým zlučovaním hlavičiek bez posunu `confirmed_at`; v SYNOTtipe a Fortune/Tipos zachovaj adaptívne plánovanie aj pôvod identít. V `ingestion/store.py` zachovaj metriky kvality zberu aj index konfliktov, invalidáciu kontinuity a súrodé čítanie nôh/kohorty. V Inspectorovi zachovaj kvalitu zberu oddelenú od aktuálneho oprávnenia publikovať. Pred nasadením prehraj snapshot aj delta z oboch verzií producenta, lokálne scenáre Inspectora a [offline produkčnú vzorku](identity-production-coverage.md#9-reprodukcia) s dočasným registrom. Pokles počtu abstencií nie je schválenie namespace.
