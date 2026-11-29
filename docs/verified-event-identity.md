# Overená identita zápasu

Scanner a Inspector zbierajú natívnu ponuku bez nového filtra zberu. Publikujú len príležitosti, pri ktorých sa dajú všetky nohy doložiť ku konkrétnej inštancii zápasu. Staré fuzzy párovanie, aliasy a prepojenia zo starého registra už neautorizujú publikovanie. `MATCH_V2` ani `MATCH_TIER3` neprepínajú aktívnu cestu späť.

## Čo je dôkaz

`identity.fixture_evidence` spája presný šport, fázu, čas a dvojicu účastníkov vrátane triedy tímu. Smer `same`/`swapped` vyplýva z poradia identít, nie z kurzu či podobnosti. Pri dvojiciach sa porovnávajú obaja hráči na každej strane. Normalizácia mena zachováva interpunkciu, diakritiku a označenie družstva. Skratky a transliterácie, ktoré sa takto nezhodujú, vyžadujú overenú väzbu. Rovnaký čas alebo súťaž samy osebe nestačia.

Skupina potrebuje jeden spoločný dôkaz pre všetkých členov:

- Dôveryhodná externá kotva a zhodné identity oboch účastníkov. Pri kotve možno použiť aj presné natívne mená, ak sa zhodujú na oboch stranách. Zabudovaný Sportradar platí len pre zdokumentované prúdy FortunaSK a Tipos; ďalšie menné priestory alebo jednotlivé prepojenia patria do registra.
- Alebo tá istá overená súťaž a obaja účastníci výslovne overení v každom natívnom prúde.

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
python -m surebet.identity_registry_cli --store ./match_registry.sqlite3 verify --kind participant --bookmaker ExampleSK --source prematch --sport soccer --native 'alfa fc' --canonical 'club:alfa' --author operator --provenance 'nezávislý rozpis: identifikátor dokladu'
python -m surebet.identity_registry_cli --store ./match_registry.sqlite3 revoke --kind participant --bookmaker ExampleSK --source prematch --sport soccer --native 'alfa fc' --author operator --reason 'zamenené družstvo'
```

Návrhy vznikajú len z nezávislej externej kotvy a existujúcej overenej väzby; nikdy sa automaticky nepovýšia. Revokácia zanechá neaktívny záznam, expirácie a zmeny prechádzajú do čítanej verzie dôkazu. Pri obnove poškodenej databázy ostáva publikovanie zablokované. Pred `ack-recovery` porovnaj obnovený register s poslednými dôkazmi, najmä s novšími revokáciami; stará záloha ich nemusí obsahovať. Neupravuj SQLite tabuľky ani marker ručne.

## Publikovanie a životný cyklus

`publication.validate` znovu odvodí skupinový dôkaz a overí presný objekt vybraného kurzu. V aktuálnom lokálnom úložisku skontroluje autoritu zdroja, epochu/spojitosť, natívne ID zápasu, trhu a výberu, orientáciu, rolu účastníka, význam trhu, dostupnosť a čerstvosť. Kontroly nôh a konkurenčných hlavičiek patria do jedného konzistentného čítania. Telegram opakuje kontrolu pred každým pokusom o odoslanie, vrátane fallbacku po neúspešnej úprave. Inspector aktívne tipy kontroluje aj pri čítaní API. Panel, ktorý má iba súbor posledného skenu, nezobrazuje jeho riadky ako aktuálne použiteľné.

Identita nie je vyhodnotenie trhu. Pravidlá `SETTLEMENT_ENFORCED` a klasifikácia scannera sa nemenia; neoverené vyhodnotenie má vlastné označenie aj mimo vynútených rozsahov. Inspector pri neoverenom vyhodnotení zobrazuje matematickú príležitosť bez vkladov a odkazov na stávku. Historické súbory sa neprepisujú ani nepoužívajú ako dôkaz. Starý Telegram tip neobnoví zmena vkladu. Nový kľúč príležitosti závisí od inštancie a vybratých natívnych nôh, nie od ďalšej zúčastnenej stávkovky. Nový reálny výber alebo zmena dokladu si stále môže vyžiadať nový výpočet.

## Overenie a integrácia

```sh
python -m surebet.tests
python -m surebet.verified_identity_tests
python -m surebet.verified_identity_bench
```

Regresia prehráva presné normalizované natívne identifikátory incidentu Niké/Fortuna. Očakávané dvojice a vlastníctvo trhov sú definované nezávisle od resolvera. Korpus nie je odhad produkčnej chybovosti ani úplnosti. Autorita sa týka toho, čo máme potvrdené v lokálnom stave; po odoslaní nie je možné garantovať stav bookmakerov alebo akceptáciu tiketu.

Porovnanie na 29 prípadoch, ktoré vie spracovať aj legacy: 26 správnych, 10 falošných a 2 nenájdené dvojice pred zmenou; 14 správnych, 0 falošných a 14 nenájdených dvojíc po zmene. Nový resolver abstinoval aj v tridsiatom prípade s neznámym časom. Všetkých 15 abstencií pri skutočnej dvojici bolo očakávaných. Na dostatočne doloženom kontrolnom vstupe vyšla 1 z 1 správnych príležitostí.

Lokálny syntetický benchmark (Python 3.14, 100 stávkoviek, 20 000 natívnych zápasov, 200 príležitostí): legacy párovanie a výpočet 0,80 s; overená plná cesta vrátane kontroly zdrojov 3,34 s. Z toho párovanie 0,22 s a opätovná kontrola 2,73 s. Proces dosiahol 163 MiB po plnej ceste a 193 MiB po následných inkrementálnych meraniach; RSS je kumulatívne maximum v jednom procese. Meranie nezahŕňa sieť, doručenie Telegramom ani reálnu produkčnú záťaž.

Vetvu s adaptívnym tempom `53342a86` integruj až v oddelenej integračnej vetve a po kontrole zmien v ingestion kontraktoch, Inspector Hub/UI/testoch a systemd jednotkách. Zachovaj oba zámery: úplný zber a prevádzkové metriky bez zmeny rozpočtov, ale spoločný register, presné zdrojové identity, spojitosť a publikačná brána bez legacy fallbacku. Pred schválením nasadenia prehraj incident a vzorku PREMATCH/LIVE s reálnymi, už zachytenými hlavičkami. Zaznamenaj pokrytie, dôvody abstencií a prípady bez dostatočných väzieb. Recall dopĺňaj overením dôkazov, nie prahmi podobnosti.
