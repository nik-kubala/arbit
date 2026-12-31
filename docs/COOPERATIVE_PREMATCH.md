# Kooperatívny PREMATCH · protokol `coop/3`

Pre operátorov a agentov. Predvolene vypnuté. Bez parametra alebo s `enabled: false`
sa `python -m surebet.coop` ukončí bez otvorenia portu. Kit nespúšťa zberače,
prehliadač, prihlasovanie, BetTracker ani exekúciu. Zostávajú lokálne na každom stroji
vrátane výberu stávkoviek pre automatické stávkovanie. LIVE a automatické prihlásenie ostávajú vypnuté.

**Stav `coop/3`:** natívne zdroje (Tipos, Fortuna) sú cez kooperáciu zatiaľ zatvorené. Autorita vie prijať väzbu
platenej odpovede na pôvodný doklad (`bind`), ale natívny `ingest` odmieta a producent na `/odds/v1/coop/info`
vracia 503. Neaktivuj ich, kým nebude hotový prenos dokladu cez miestny export a jeho overené prijatie.
CDP zdroje používajú pôvodné operácie nižšie.

## Voliteľný režim s prevzatím pri výpadku

Oba stroje majú vlastnú autoritu a lokálneho producenta pre **každý** spoločný zdroj.
Po prvom spárovaní vie každý samostatne pokryť všetky povolené zdroje CDP. Pri prerušení
spojenia klesne priepustnosť. Dva uzly nevedia odlíšiť pád partnera od výpadku VPN:
oba môžu zbierať rovnaký zápas. Bez nezávislého rozhodcu nemožno súčasne zaručiť
výlučné vlastníctvo, plný výkon aj automatické prevzatie v oboch smeroch.

- Pri funkčnom spojení vydáva všetky povolenia `proxmox2`. V zoradených kľúčoch má prednosť
  Mac pri prvom a treťom zdroji každej trojice, `proxmox2` pri druhom. Meškanie, výpadok
  alebo chýbajúca lokálna šablóna menia prioritu po jednotlivých stávkovkách. Pri čakaní na
  riedke povolenia sa oneskorenie počíta najneskôr od prvého povoleného štartu bez výsledku.
  Pri prvom prenose prenájmu alebo bez spojenia má už zaplatený štart navyše 8 s na odpoveď.
  Ďalšie štarty túto rezervu neobnovia. Platnosť cien ani dôkazov sa nemení.
- Mac skúša spojenie každých 250 ms, aj ako samostatný zberač. `proxmox2` obnoví posluch
  po návrate nakonfigurovaného tunela. Mac odpovie na jednorazovú výzvu do 0,8 s.
  Potvrdením prenechá štarty spoločnej autorite. Na `proxmox2` zaniká spojenie 2 s
  od vydania poslednej potvrdenej výzvy. Mac prestane používať vzdialenú autoritu už po
  1,2 s od odoslania odpovede. Samostatné štarty Macu čakajú od jej odoslania 2,25 s plus
  rezervu `G = max(1, 1/R) + 0,15` s pre spoločný limit `R` požiadaviek/s. Platí to
  aj pri strate potvrdenia. Spoločná autorita čaká `G` od spojenia pred použitím celého limitu.
- Bez spojenia pri `R ≥ 2` každý uzol smie minúť najviac `floor(R/2)` povolení za 1,15 s.
  Pri `R < 2` majú striedavé časové okná šírky `G + 1,75` s od epochy UTC.
  Mac má párne okná, `proxmox2` nepárne. Povoľuje sa iba prvých 0,75 s okna.
  Medzera pokrýva `G` aj odchýlku oboch hodín. Pri 1/s má uzol okno každých 5,8 s;
  malé limity môžu predĺžiť čakanie na prvý štart. Odpojenie nedáva právo obísť tempo.
- **Predpoklady:** stabilná synchronizácia UTC na oboch strojoch, vrátane výpadku VPN.
  Čas použitý na rozdelenie okien musí byť na každom stroji do 0,5 s od UTC. Odchýlka
  miestneho času od monotónneho sa kontroluje medzi vzorkami aj voči základni obnovovanej
  po 60 s. Skok nad 0,25 s alebo návrat monotónnych hodín ruší aj samostatné prenájmy,
  výzvu, reláciu a export. Nasleduje 21 s bez štartov. Uspanie musí potvrdiť nezávislé
  meranie času vrátane spánku (`CLOCK_BOOTTIME` na Linuxe, `CLOCK_MONOTONIC` na macOS).
  Po jednorazovom skoku do 0,5 s od poslednej vzorky aj od overenej základne, pri
  pokračujúcich monotónnych hodinách, sa po 21 s obnovia iba podiely `R ≥ 2`.
  Stav `integer` prežije reštart. Väčší nepotvrdený skok alebo návrat monotónnych hodín
  vyžaduje novú potvrdenú výmenu. Pri zmene základne monotónnych hodín po reštarte alebo
  posune nad 0,25 s od uloženej základne sa riedke okná uzavrú. Pri odchýlke 7 ppm od
  posledného spárovania je to z nulového rozdielu približne 9 h 55 min (pri počiatočných
  8 ms približne 9,6 h). Samotný reštart rozdiel nevynuluje. Na bezpečné obnovenie
  treba nové spárovanie. Zhoda dvoch hodín nedokazuje správnosť UTC.
  Pri neistých hodinách kooperáciu nepovoľuj.
- Zmena relácie ruší staré prenájmy, kurzory a dôkazy. Nový prenájom má nový náhodný
  identifikátor; počítadlá štartov a odstup sa zachovajú. Po reštarte autorita čaká 21 s,
  počas ktorých už hlási zákazy. Vracajúci sa `proxmox2` dovtedy nežiada Mac o odovzdanie.
  Lokálne katalógy, účty, prihlásenia, výber pre stávkovanie a BetTracker zostávajú oddelené.

## Spoločné pravidlá a základný režim

- V základnom režime je `proxmox2` jediná autorita. `mac-mini` má prednosť pri hromadnom zbere aj overovaní.
  Na rôznych stávkovkách môžu súčasne pracovať rôzne uzly. V jednej stávkovke drží
  celý PREMATCH jeden uzol, vrátane Tipsportu. Výber požiadaviek, priorita overenia,
  AdaptiveRate a backoff zostávajú v existujúcom zberači.
- Správa o stave každých 250 ms obnovuje prenájom na 3 s. Rozhoduje vek posledného
  úspešného prenosu; Mac má výhodu 2 s. Pri oneskorení 8 s alebo po strate prenájmu
  s oneskorením aspoň 2 s sa pracovník stiahne na 15 s.
  Kým zálohe chýba lokálna definícia otvoreného trhu, môže dostať zber na doplnenie katalógu
  (preferencia do 10 s, ďalší pokus po 300 s pre rovnaký odtlačok zápasu a trhu).
  Nový trh má vlastný pokus. Evidencia je obmedzená na 4 096 čakajúcich a 20 000 posledných pokusov.
  Nový držiteľ čaká na koniec prenájmu. Dostupnosť požadovaného detailu v tomto čase nie je zaručená.
- Po štarte je autorita 21 s zatvorená. Pri výpadku autority v základnom režime nepovoľuje nové požiadavky.
- Po lokálnom čakaní musí každý kontrolovaný HTTP štart dostať samostatné povolenie
  cez privátny UNIX socket do 150 ms. Autorita uplatní nižší z účinných stropov
  držiteľa a miestnej konfigurácie, odstup štartov a rezervu na doručenie (kĺzavé
  okno 1,15 s podľa monotónnych hodín). Pri výmene držiteľa počítadlá ostanú. Zamietnuté povolenie môže znížiť
  priepustnosť. Natívny klient nesleduje presmerovania a pri úspechu aj 404 znova overí pôvodný
  prenájom. Už odoslanú požiadavku nemožno vziať späť. Zákazy a backoff platia aj pri neskorej odpovedi.
  CDP pokrýva požiadavky kontrolované `createBudgetPermit`; nezaručuje zachytenie iných
  procesov ani WebSocketov. Lokálne `ready` pred otvorením karty iba overí držiteľa, nič
  neúčtuje a neoprávňuje odoslať požiadavku. Jednoznačne neodoslaný pokus sa nezapočíta
  do chýb stránky ani učenia tempa. Pri súbehu s povoleným štartom má prednosť skutočná
  odpoveď alebo chyba. Fortuna pri `standby` dokončí rozbehnuté úlohy a počká 0,5 s.

## Kedy zber stojí

- `offline` označuje oneskorenie inak povoleného uzla. Druhý uzol môže prevziať prácu
  po skončení prenájmu. Výpadok spojenia s autoritou v základnom režime zablokuje nové štarty na Macu.
- Iba pri voliteľnom prevzatí: keď v existujúcom adresári chýba súbor **miestneho** schválenia
  a všetky spoločné vstupy vrátane stropu sú platné, `offline` vylúči daný uzol.
  Jeho partner potrebuje vlastné schválenie. `proxmox2` môže účtovať povolenia Macu
  aj bez vlastného schválenia, vrátane presného overenia pre Mac; vlastný zber a overenie má zakázané. Koordinátor
  schválenie nikdy nevytvára. Spoločný STOP zadaj explicitne na oboch uzloch.
- `hold` blokuje oboch držiteľov pri chýbajúcom schválení guardu v základnom režime, vypnutí alebo neplatnom
  vstupe. Autorita uloží `state/<book>.<node>.hold`. Ani odpojenie, ani reštart ho nezruší.
  Až ten istý uzol s platnými vstupmi môže nahlásiť `ready`. Pri voliteľnom prevzatí sa známe zákazy
  a pozastavenia ukladajú na oboch uzloch. Vzdialený `hold` uvoľní iba potvrdená výmena.
  Samotné `offline` ho nezruší. Nečitateľný guard, symlink či chýbajúci adresár sú neisté vstupy.
- Pred povolením pripraví autorita pre každý zdroj a pôvodcu `state/<book>.<node>.hold.pending`
  (jeden bajt `1`). Ak zápis `.hold` zlyhá, prenájom je už odvolaný. Autorita skráti pripravený
  súbor na nulu; prázdny súbor po reštarte znamená `hold`. Ďalšie hlásenie zopakuje zápis `.hold`.
  Chyba zápisu ani odstránenia nezruší blokovanie a nepreruší `hello` ani prenos STOP iného zdroja.
  Neznámy záznam (`hold_record_unknown`) vyžaduje ručnú kontrolu. Pri zlyhaní oboch zápisov
  ostáva zákaz iba v pamäti: pred reštartom over stav na oboch uzloch. Pri návrate na staršiu verziu
  musí mať každý prázdny `.hold.pending` aj príslušný `.hold`.
- `backoff` bez dôkazu o trvaní vytvorí `state/<book>.backoff` a spoločný `hold`.
  Súbor nesie čas posledného hlásenia `backoff` a pri Fortune identitu pauzy
  (`[unixové sekundy, "<proces>.<poradie>"]`), platí aj po reštarte sidecaru.
  Pri `coop_pause=2` opakované čítanie identifikovanej pauzy zachová čas dávky producenta.
  Staršie hlásenie pauzu neuvoľní. Prázdny, poškodený alebo nečitateľný súbor (aj zo staršej verzie)
  neuvoľní žiadne hlásenie: uzly ostanú zablokované do ručného vyriešenia.
  Pri voliteľnom prevzatí ho uvoľní až čerstvé použiteľné hlásenie pôvodného producenta a na partnerovi
  potvrdená výmena. `stale`, `syncing`, TTL zdravia ani iná pauza ho neuvoľnia.
  Výnimkou je pri `coop_pause=2` iba studený štart Fortuny po skutočnom skončení pauzy, keď
  dôkaz `[clear, začiatok, koniec, pauza]` v `syncing`/`stale` ohraničene uvoľní `fortuna.backoff`
  na prvý platený pokus; aktívne/neznáme pauzy, STOP, zamrznutý export ani ostatné zdroje neuvoľní.
  Producent musí ukončenú pauzu poznať. Ak skončila pred jeho štartom, `začiatok` je jej uložený termín
  (najviac 24 h starý) a nesmie predchádzať poslednému uloženému hláseniu `backoff`, ani keď sa
  reštartuje producent aj sidecar. Po strate alebo poškodení
  stavu AdaptiveRate zostanú oba uzly zablokované do ručného vyriešenia.
- Pri voliteľnom prevzatí zostáva `fortuna.backoff` so samotným časom zablokovaný aj po reštarte.
  Každé predĺženie má novú identitu zloženú z identifikátora procesu a poradia. Producent číta
  rozsah, termín a identitu naraz. Pri nesúlade termínov HTTP a AdaptiveRate rozsah nepotvrdí.
  Známu pauzu ukončí iba `clear` tej istej alebo neskoršej pauzy toho istého
  procesu, aj pri `ok` a `degraded`. Keď sa zápis predĺženia u producenta nepodarí a oba procesy
  sa reštartujú, koniec staršej uloženej pauzy nič neuvoľní. Chýbajúca, poškodená alebo nesúvisiaca
  identita ostáva zablokovaná do ručného vyriešenia. Aktívna obnovená pauza bez identity dostane novú.
- Voliteľné prevzatie pridáva k miestnemu `coop_health=1` voľbu `coop_pause=2`. V `health.reasons` potom môže byť pri overenej
  pauze `[local|pair, začiatok, koniec]` v unixových sekundách, pri Fortune navyše identita pauzy.
  Fortuna hlási aj neurčitú pauzu `[hold, pauza]` a jej koniec `[clear, začiatok, koniec, pauza]`.
  Hodnota `1` vracia iba prvú trojicu, nikdy `clear`: producenta a sidecar aktualizuj spolu. Pôvodný export má naďalej prázdne dôvody. Bez tohto rozšírenia
  sa pauzy považujú za neurčité. Niké: `paused` z platnej generácie s doloženým brzdením
  AdaptiveRate a termínom je spoločná pauza. Po jej skončení môže `recovering` dostať
  nové platené povolenie. `recovering`, `reconnecting` a `lost` nepotvrdzujú ceny.
- Fortuna: pauza vyradí len miestneho producenta (`offline`), ak pri každom zlyhaní v sérii
  úplný reťazec príčin dokladá `ECONNREFUSED` alebo `ENETUNREACH` pri priamom spojení bez HTTP odpovede.
  Pri neurčitej `ConnectionError`, chybe DNS, TLS či proxy, resete, prerušenej odpovedi alebo
  zmiešanej sérii zostanú počas pauzy zablokované oba uzly.
  HTTP 503 s časom určeným transportom vrátane `Retry-After` blokuje oboch. Ak už AdaptiveRate
  pridelil prvej pauze identitu a HTTP ešte nedoplnilo dôvod, oba uzly čakajú na `clear` cez
  spoločný `hold`. Výslovný zákaz alebo `ACCESS-STOP` má prednosť aj počas pauzy.
  Oba uzly od prijatia merajú spoločnú pauzu monotónne, najviac 86 400 s;
  dlhšia či neznáma lehota ostáva neurčitá. Ďalšie hlásenie môže čakanie predĺžiť.
  Aktívna pauza naďalej vylučuje svojho producenta aj po vypršaní spoločného čakania.
- Pri prijatí spoločnej pauzy uzol odvolá prenájom a zapamätá si termín ešte pred zápisom.
  Pre každého pôvodcu má v `state/` vopred pripravený `<book>.<node>.pending` (`[]` bez pauzy).
  Pred atómovou výmenou `.pause` uloží do `.pending` celú dĺžku `[sekundy]`. Po reštarte
  odčaká nanovo dlhšiu z oboch hodnôt. Partnerovi posiela iba zvyšok vlastnej pauzy.
  Chyba zápisu alebo odstránenia (`pause_io_hold`) spôsobí spoločný `hold`. Uzol zápis opakuje
  bez posunu termínu. Pokračovať možno až po úspešnom zápise, vypršaní oboch lehôt a uvoľnení
  všetkých zákazov. Vzdialený `hold` vyžaduje potvrdenú výmenu.
  Nečitateľný či neúplný záznam alebo osamotený `.pause.tmp` bez doloženej dĺžky
  (`pause_record_unknown`) blokuje danú stávkovku do ručného preverenia na oboch uzloch.
  Pred ďalším štartom zachovaj všetky súbory a over posledné hlásenie producenta.
- Explicitný zákaz, STOP a neznáme zdravie producenta majú prednosť. Autorita okamžite zablokuje
  stávkovku a odvolá prenájom pred zápisom `state/<book>.stop`. Aj pri chybe zápisu (`stop_write_failed`)
  zostáva `stop` v pamäti. Pri prevzatí ho Mac hlási aj cez `lease`, oba uzly cez `hello`.
  Zápis opakujú pri ďalších kontrolách aj po zmiznutí pôvodného dôvodu. Bez automatickej obnovy.
- Pred prvým povolením pripraví autorita samostatný `state/<book>.stop.pending` (`idle` a nový riadok).
  Ak zápis `.stop` zlyhá, do pripraveného súboru uloží `stop` a nový riadok. Po reštarte stačí
  na STOP tento záznam alebo samotná prítomnosť `.stop` vrátane neplatného odkazu.
  Neúplný či nečitateľný denník (`stop_record_unknown`) blokuje danú stávkovku do ručného preverenia.
  Zachovaj oba súbory aj pri návrate na staršiu verziu; pred návratom over každý STOP aj v `.stop`.
  Ak zlyhá aj denník a pred doručením partnerovi sa stratí pamäť, zákaz nemusí byť doložiteľný.
  Pri výpadku spojenia sa nový zákaz nemusí doručiť. Pred obnovou over oba uzly.

## Hranica siete

Jeden TCP rámec v každom smere: 4 bajty dĺžky v sieťovom poradí, 32 bajtov
HMAC-SHA256 a presné UTF-8 bajty JSON. Najviac 128 KiB vrátane podpisu,
16 obslúh, 0,5 s na výmenu. Vstup podpisuje `coop/3/request` + JSON
`{op,body,at,nonce}` (iba CDP `ingest` má navyše `anchor`). Podpis odpovede pokrýva
`coop/3/reply`, binárny SHA-256 vstupu bez dĺžky a JSON `{body,at}` v tomto poradí.
Časy sú unixové sekundy. Čerstvý náhodný `nonce` (32 hex), odchýlka do 0,5 s,
najviac 8192 nonce za 2 s. Neplatný rámec zavrie spojenie.
Jediný vzdialený klient je Mac; identitu neurčuje telo. Šifrovanie zabezpečuje VPN.

Pri voliteľnom prevzatí má obálka požiadavky navyše `revision: 4` (vyžaduje sa už pri `hello`) a `session`: `null` pre `hello`,
inak identifikátor aktuálnej relácie. `hello`
posiela `{instance,challenge,states}`, odpoveď `{session,challenge,states}`. `instance`,
výzva a relácia sú náhodné identifikátory (32 hex). Prvá výzva, relácia pred potvrdením
a výzva počas studeného štartu sú `null`. `states` mapuje povolené kľúče na
`{status,limit}` (`ready/offline/hold/stop`, spoločný strop), od Macu navyše `seed` (boolean,
potreba lokálneho katalógu). Počas spoločnej pauzy jej pôvodca pridá `pause`
(zostávajúce sekundy). Mac hlási pauzu aj okamžite v relácii cez `pause`
`{book,seconds}` → `{ok}`. Čas partnera sa neposiela späť. Aktivácia relácie vyžaduje zhodu zdrojov a stropov.
Nová inštancia Macu dostáva novú reláciu. Dátové operácie oboch režimov:

| Operácia | Povolené polia `body` | Odpoveď |
|---|---|---|
| `lease` | `book, instance, status` (`ready/offline/hold/stop`), `lag_ms, ceiling`, voliteľne `handled` | `fence: null` alebo `fence, since, until, seq` a prípadne `verify` |
| `permit`, `valid` (CDP) | `book, fence` | `ok` (iba `permit` spotrebuje rozpočet) |
| `permit` (natívne) | `book, instance, fence, purpose` (`collect/verify`), `ticket` | `ok, grant_id, granted_at` |
| `valid` (natívne) | `book, instance, fence, grant_id, admitted_at, started_at, finished_at, outcome, payload_hash` | `ok`, raz pre každý štart |
| `bind` (natívne) | `book, instance, fence, grant_id, obs_hash, cov_hash, read_epoch, read_seq, delivery_mode` | `ok`, raz pre každý štart |
| `ingest` | `book, fence, seq, ticket, rows` | `ok` |
| `withdraw` | `book, fence, seq, fixtures` (1–64 odtlačkov zápasov) | `ok` |
| `pull` | `book, fence` (prvýkrát `null`), `after` | `fence: null` alebo `fence, owner, since, until, seq, changes` |
| `verify` | `book, fence, ticket` | `ok` znamená zaradenie do frontu |

`obs_hash` vzniká pri dekódovaní z ID štartu, časov, odtlačku tela a pôvodného dokladu vrátane rozsahu; `cov_hash`
z verejných odtlačkov pokrytých trhov a výberov. Zámena odpovede, dokladu alebo rozsahu sa preto nezhoduje ani pri
rovnakej cene a čase. `bind` odíde až po overení zápisu v miestnom `OddsStore` na presnom kurzore a pred projekciou.
Rovnaký zápis patriaci inému štartu, neskorší kurzor ani stránka s viacerými zápasmi väzbu nedostanú.
`bind` nič nezverejňuje a lístok neuzatvára.

Mac posiela v `anchor` čas prijatia prvého plateného povolenia daného prenájmu.
Autorita ho vzťahuje na čas udelenia; oneskorenie odpovede sa pripočíta k veku dôkazu.
CDP `ingest` pri voliteľnom prevzatí má v podpísanej obálke aj `offset` (±0,5 s), najvyšší rozdiel
medzi prijatím a podpísaným časom odpovede na povolenie alebo obnovu od prvého štartu.
Pri pomalom posune hodín smie iba zvýšiť vek dôkazu. Predchádzajúce zostavenia `coop/3`
s inou revíziou nie sú kompatibilné, pri zmene verzie zastav a aktualizuj oba uzly.
Pri `pull` z vlastného zberu Mac dostane pôvodné časy. Pri zbere zálohy prepočíta
časy dôkazov podľa podpísaného času odpovede a začiatku volania. Expirácia sa zaokrúhli
skôr, začiatok prenájmu neskôr. Čas zápasu sa nikdy neposúva. Vyžaduje sa stabilný
rozdiel hodín. V základnom režime, ak sa čas autority od štartu rozíde s monotónnym časom o viac než 0,25 s,
autorita odvolá prenájmy pri kontrole a raz za epizódu ohlási `coop: clock_drift`.
Over synchronizáciu na oboch uzloch; koordinátor hodiny neopravuje.

`seq` rastie po jednom pre oba druhy zmien v rámci prenájmu. Pri vyradení zápasu,
zmene identity alebo strate otvoreného trhu sa stiahne predchádzajúci zápas bez
predĺženia platnosti zvyšku prúdu. `rows` obsahuje 1–64 trhov
`{fixture,market,start,at,ttl,open,cells}` s najviac 64 výbermi `{id,price,at}`.
Identifikátory sú 128-bitové odtlačky BLAKE2s lokálnej identity vrátane významu a orientácie.
Názvy, URL, `extra`, surové odpovede, súkromné údaje a voľný text sa medzi uzlami neposielajú.
Neznámy trh zostane v samostatnom OddsStore bez klasifikácie. Použiteľný význam vyžaduje
zhodu s lokálnou šablónou. Otvorený trh vyžaduje vlastné potvrdenie a dôkaz pre každý
výber po povolení, vek pod 15 s a pod vlastným TTL. Čiastočný návrat nemusí stačiť.
Tipsport a Stake používajú najskorší možný platený štart počas volania CDP. Stake vyžaduje
na každom aktívnom výbere s cenou vlastné natívne ID a zhodný čas (`coop_observed_at`).
Prijímač akceptuje tieto časy len so zapojeným kooperatívnym socketom. Pri úplnom prechode
Tiposu môže trh zdediť čas zápasu len pri zhodnom pozorovaní a rovnakom potvrdení každého
výberu. Ak je uvedený počet trhov, musí sa zhodovať s počtom jedinečných trhov. Nezmenené ceny sa obnovia
z presných `selection_confirmed` cez lokálny `OddsStore`. Samotná hlavička nestačí.

Mac s lokálnym exportom číta každých 250 ms posledný súvislý úsek prijatých zmien
(do 128 zmien a 120 KiB na stávkovku). `changes` obsahuje `{seq,ticket,rows}` alebo `{seq,fixtures}`.
`since` je čas prvého povolenia a `until` platnosť zdroja pri poslednej dávke cien. Samotné
čítanie, stiahnutie ani heartbeat platnosť nepredĺžia. Po medzere alebo zmene prenájmu Mac zahodí
starý stav; chýbajúce trhy čakajú na nový dôkaz. Kurzor sa posunie po zápise celej dávky.
Chyba spojenia alebo zápisu vynuluje kurzor aj lokálnu kópiu. Novšie lokálne pozorovanie
vyradí prekonaný trh, ostatné trhy v dávke sa spracujú.
Každý uzol používa vlastný katalóg a `OddsStore`. Zápas objavený iba na zálohe potrebuje na Macu
lokálnu šablónu po jeho návrate.

Lokálny `POST /odds/v1/refresh` používa `RefreshCoordinator`. Pre nový dôkaz treba
jeden trh a konkrétne výbery. Požiadavka Macu a pokyn držiteľovi používajú rovnaký lístok
`{id,fixture,market,selections,deadline}`: náhodné ID, odtlačky a termín. Najviac 32 čakajúcich overení.
Držiteľ zavolá svoj lokálny refresh s `force_fresh`, načíta zmeny a vráti označený
trh. Úspech vyžaduje nové povolenie, zhodu ceny, roly a času výberu s lokálnym potvrdením C4,
zápis do miestneho úložiska a platný prenájom. Každý lístok vráti vlastný čas potvrdenia;
novšia cena odlišná od dôkazu ho zneplatní. `handled` označí vykonaný pokus a uvoľní
poradie ďalšiemu lístku. Samo nepotvrdzuje výbery a nečerpá rozpočet.

## Príprava a návrat

1. Pre oba uzly priprav mimo Git kópiu `tools/coop-macos/coop.example.json`. Nastav `node` na
   `mac-mini` alebo `proxmox2`. Do schválenia nechaj `enabled: false`.
   Absolútne cesty, súkromný `state` (0700), `key_file` (32 náhodných binárnych
   bajtov výlučne pre tento pár) a odlišný `wire_key_file` pre miestny export
   (ASCII, aspoň 16 znakov). Oba súbory vlastní proces, režim 0600. Miestny kľúč sa
   medzi strojmi nekopíruje. Musí súhlasiť s miestnym `INGEST_REMOTE_TOKEN` producentov aj čítačov.
2. `interface`: tunel `utunN` na macOS, `tailscaleN` alebo `wgN` na Linuxe.
   Klient macOS pri voliteľnom prevzatí pri každom spojení nájde jediný `utunN` s presnou adresou `local`,
   overí jeho index, nastaví `IP_BOUND_IF` a viaže len `local`. Prečíslovanie je prípustné;
   zmena adresy, nejednoznačnosť alebo chyba väzby spojenie zastaví.
   `local` a `peer`: presné IPv4 tunela v rovnakom rozsahu Tailscale alebo RFC1918,
   na druhom stroji opačne. `port`: spoločný TCP port ≥1024. ACL povoľ iba tento pár.
   Vyžaduje sa synchronizácia hodín a väzba socketu na tunel. Na `proxmox2` nastav
   `export_port` na samostatný lokálny port. Pre druhý Scanner nastav samostatný `export_port`
   aj na Macu; `null` na Macu znamená iba zber bez miestneho kooperatívneho exportu.
3. Použi skutočné `bookmakers_file`, `sites_file`, `denials_file` a `approval_file`
   miestneho guardu (na serveri `/run/surebet-server/live-approved`). Chýbajúci vstup
   blokuje zber. `denials_file` musí už existovať ako objekt JSON. Jeho obsah vrátane
   prípadného prázdneho stavu musí overiť operátor; existujúce zákazy zachovaj.
   Pre každý povolený kľúč registra nastav `sources` s portom lokálneho
   producenta, prúdom `prematch` alebo `prematch-cdp` (Tipsport) a cestou k markeru
   STOP. Oba uzly potrebujú verziu exportu s [voľbou `coop_health=1`](SHARED_CONTRACTS.md);
   neurčité `unusable` staršieho producenta blokuje zber. Over miestne povolenie revalidácie.
   MonacoBet a Chance sú vylúčené.
4. Oba uzly vyžadujú rovnaký checkout s `coop/3`. Bez nových polí zostáva jediná autorita.
   Pre voliteľné prevzatie pridaj na oboch strojoch `protocol: "coop/3"` a rovnaký objekt `pair_limits`
   s číselným stropom 0,05–100 pre každý kľúč `sources`. Strop nesmie presiahnuť účinný limit
   ani na jednom stroji. Nižší miestny limit blokuje zdroj. `enabled: false` ponechaj do schválenia.
   Prvé potvrdenie uloží do súkromného `state/coop3.pair` rolu, limity a časovú základňu.
   Nekopíruj tento súbor ani stav medzi strojmi. Bez prvého potvrdenia nie sú miestne štarty povolené.
   Zmena roly, limitov alebo návrat k jedinej autorite vyžaduje zastavenie oboch uzlov a archiváciu
     tohto súboru na každom z nich. Zachovaj všetky STOP, `hold`, `backoff`, `pause` aj `pending`.
    Pred návratom na staršiu verziu nechaj pri vypnutých zberačoch dobehnúť všetky spoločné pauzy.
   Po schválení aktivácie musí každý zúčastnený producent dostať `SUREBET_COOP_SOCKET` s absolútnou
   cestou `state/permit.sock`; natívny aj totožné `SUREBET_NATIVE_STOP_FILE`.
   V `PoliteHTTP` sa zapája výhradne `lane="prematch"`; iné prúdy nepovažuj za pokryté.
   Vylúč paralelné nezapojené zberače. Prispôsob cesty v `tools/coop-macos/sk.arbit.prematch-coop.plist`;
   šablóna LaunchAgentu je zakázaná a bez automatického reštartu. Pred aktiváciou
   skontroluj `plutil -lint` a schválené nastavenia na oboch uzloch.
5. Až po schválení nastav `enabled: true`, spusti `python -m surebet.coop <súkromná-konfigurácia>`
   najprv na proxmox2, potom na Macu (pri použití LaunchAgentu povoľ šablónu a spusti ju manuálne).
   Spusti zapojených producentov. Pre Scanner a Inspector na každom stroji nastav daný kľúč
   v `INGEST_REMOTE` výlučne na `http://127.0.0.1:<export_port>` a `INGEST_REQUIRE_REMOTE=1`.
   Producent používa svoj pôvodný lokálny export. Na oboch čítačoch over čerstvé natívne výbery
   aj presnú revalidáciu. Zber sa nesmie rozbehnúť bez platného guardu.
6. Návrat: zastav oba zapojené zberače, potom koordináciu. Po vypršaní prenájmu obnov
   pôvodný export a odstráň voľbu socketu iba u jediného pôvodného producenta.
    Zachovaj zákazy, pozastavenia, guard, naučené tempo aj históriu. Verziu protokolu
    meň na oboch uzloch pri zastavenej koordinácii.

### Vypnutý príklad a hranice reštartu

Príklad polí pre súkromné kópie na oboch uzloch, ak `sources` obsahuje iba Fortunu
a Tipos. Natívny zber ostáva uzavretý aj po schválení stropov. Ide o výsek konfigurácie:

```json
{"enabled": false, "protocol": "coop/3", "pair_limits": {"fortuna": 1, "tipos": 1}}
```

Samotný dohľad obnovuje spojenie, kým bežia oba procesy. Dodaná šablóna má
`Disabled=true`, `RunAtLoad=false`, `KeepAlive=false`. Linuxový service pre koordinátor
sa nedodáva. Návrh pre samostatne schválené zapojenie:

- Linux: osobitná jednotka pre `python -m surebet.coop <súkromná-konfigurácia>`,
  `Restart=on-failure`, `RestartPreventExitStatus=2`, `RestartSec=10s` a limit počtu štartov.
  Mac: osobitný LaunchAgent s `KeepAlive` → `Crashed=true` a `ThrottleInterval=10`.
  Reštartovať iba havarovaný proces. Chybnú konfiguráciu, ručné zastavenie ani guard STOP
  automaticky neobnovovať. Spustenie po štarte stroja vyžaduje samostatné schválenie.
- Zachovať ten istý súkromný `state`, kľúče, zákazy a stropy. Pred návratom producentov
  overiť ich väzbu na `permit.sock`, pri Stake aj v Gateway. Prehliadače, producenti a čítače
  potrebujú vlastný dohľad. Po návrate overiť oba exporty cez Scanner a čerstvé dôkazy,
  samotný úspech `ready` ani `permit` nestačí. Napríklad Tipos môže po studenom štarte
  na `standby` čakať na ďalší cyklus až 180 s. Riedke okná môžu presiahnuť platnosť dávky.

Offline z dočasného adresára s `PYTHONPATH` na koreň: `python -m unittest surebet.coop.tests surebet.coop.tests_pair surebet.coop.tests_remediation surebet.coop.tests_failover`,
`python -m surebet.coop.simulation`. Dlhšia kontrola rozpočtov so 60 semenami:
`python -m surebet.coop.tests_failover`. Testy vyžadujú závislosti z `requirements.txt`
vrátane `websocket-client` a Node. Pre Node: `node --test <repo>/tools/bet365-cdp/test-coop-permit.mjs`.
