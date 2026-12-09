# Inšpektor kurzov (`python -m surebet.inspector`)

Lokálny webový nástroj na kontrolu kurzov zo zbernej vrstvy (`surebet/ingestion`): záložka pre každú
zapnutú stávkovku, strom šport → súťaž → zápas, kanál zmien v reálnom čase, detail zápasu s pohybmi kurzov,
stavom trhov a dôvodmi (ne)zaradenia do arbitráže, diagnostika a ručné hľadanie arbitráží.

Inšpektor **nič nezbiera**. Číta iba exporty `/odds/v1` lokálnych procesov (scanner s `INGEST_SERVE=1`,
`python -m surebet.ingestion serve`, receiver Tipsportu, dashboard Fortuny, devsource). Otvorenie stránky
nespustí scraping ani žiadnu požiadavku na stávkovku. Neposiela Telegram, nepodáva tikety.

## Spustenie

```bash
source venv/bin/activate

# 1) zber: scanner s exportom (alebo samostatný zber bez scannera)
INGEST_SERVE=1 python -m surebet.main                  # BOOKMAKERS z .env, export na 127.0.0.1:8770
#   alebo: python -m surebet.ingestion serve           # len zber adaptérov z BOOKMAKERS + export

# 2) inšpektor v druhom termináli
python -m surebet.inspector                            # http://127.0.0.1:8790
```

Ďalší zberač v inom procese alebo vetve (napr. TIPOS z vetvy `feat/tipos-ingestion`, ktorý v tejto vetve nie je):

```bash
# terminál A – worktree vetvy s adaptérom TIPOS (zber robí tento proces, nie inšpektor)
BOOKMAKERS=tipos python -m surebet.ingestion serve --port 8772
# terminál B – inšpektor v tomto worktree
python -m surebet.inspector --export http://127.0.0.1:8772
```

Voľby: `--port` (8790), `--host` (len localhost; iná adresa vyžaduje vlastnú ochranu), `--export URL`
(opakovateľné), `--only-export` (ignoruje `BOOKMAKERS`/`INGEST_REMOTE`, číta len zadané exporty),
`--history-dir` (`inspector_history` v pracovnom adresári), `--retain-days` (30), `--retain-mb` (10 240 na stávkovku),
`--min-free-mb` (5 120; rezerva voľného miesta na disku). Ako sa limity skladajú: „Uchovávanie dát“ nižšie.
Token pre vzdialené exporty: `INGEST_REMOTE_TOKEN` (hlavička `X-Odds-Token`).
Viac scraper serverov naraz (push, publisher, záložky Servery/Stávkovky/Kurzy): `docs/unified-odds-dashboard.md`.
Arbitráž používa len stávkovky s overenou rodinou (register, `--family`, súbor producentov); inak fail closed.

### Testovacie dáta bez stávkovky

```bash
python -m surebet.inspector.devsource --demo                 # syntetické DemoBetA/DemoBetB na :8771
python -m surebet.inspector.devsource --replay tipsport      # zaznamenané dáta adaptéra, posunuté do „teraz“
python -m surebet.inspector --only-export --export http://127.0.0.1:8771 \
    --family DemoBetA=DemoBetA --family DemoBetB=DemoBetB   # demo stávkovky nemajú overenú rodinu
kill -HUP <pid devsource>                                    # simulovaný reštart zberača (nová epocha)
```

Devsource je lokálny `OddsStore` + `wire`, plnený cez `BatchBuilder` ako skutočný adaptér. `--demo` obsahuje
jeden skutočný surebet (1X2) a pasce, ktoré surebet byť nesmú: iná čiara totals, trh vrátane predĺženia,
pozastavená dvojitá šanca, starý kurz, trh bez overeného významu, simulovaný výpadok LIVE zdroja. `--replay`
používa `recorded()` z `surebet/bookmakers/<kľúč>/tests.py` a kurzy mení deterministicky – nie sú to živé dáta.

## Import XLSX v záložke Identita & Review

Upravený zošit môže mať ľubovoľný názov s príponou `.xlsx`. Import podporuje interné odkazy na hárky relatívne k zošitu aj absolútne od koreňa XLSX balíka. **Náhľad importu XLSX** skontroluje obsah bez zápisu; zmeny uloží až explicitné potvrdenie.

## Ako to funguje

```mermaid
flowchart LR
  A[adaptér / zberač] --> S[(OddsStore zberača)]
  S -- "/odds/v1 sources + changes (kurzor epoch/seq), vlákno na každý zdroj" --> H[Hub: dráha na stávkovku]
  H --> L1[dráha TIPOS: OddsStore + Tracker + SQLite]
  H --> L2[dráha Fortuna: OddsStore + Tracker + SQLite]
  L1 & L2 -- "/api/stream?bk (SSE, id = seq dráhy)" --> UI[prehliadač]
  L1 & L2 -- "/api/feed (stránkovanie z disku), /api/tree, /api/event, /api/diag" --> UI
  L1 & L2 --> R[ArbSearch: resolve → bridge._event → merge_sources → find_surebets]
```

- **Záložky stávkoviek**: `BOOKMAKERS` (identita z `INFO.bookmaker`) ∪ stávkovky, ktoré práve hlási niektorý
  export. Zapnutá stávkovka bez dát je „nedostupná“/„čaká“, nie skrytá; stávkovka mimo `BOOKMAKERS` zmizne,
  keď ju export prestane hlásiť. Nový adaptér nepotrebuje zmenu frontendu.
- **Dráhy stávkoviek**: každá stávkovka (identita `INFO.bookmaker`) má vlastný `OddsStore`, `Tracker`, zámok,
  číslovanie záznamov (seq), históriu na disku a štatistiky. Každý zdroj (export × stávkovka × zdroj) číta
  vlastné vlákno s vlastným kurzorom; záplava zmien jednej stávkovky nezdrží čítanie ani nezmaže históriu inej,
  výpadok exportu jednej stávkovky nemení stav ostatných. Technické zdroje jednej stávkovky (napr. PREMATCH
  a LIVE) zostávajú v jej dráhe oddelené menom zdroja; overená rodina (`Hub.family`) rozhoduje len v arbitráži.
- **Čítanie exportov**: lokálne, bez limitov stávkoviek a bez požiadaviek na stávkovky. Do 5 s od poslednej
  zmeny sa zdroj číta každých 0,2 s, inak raz za 1 s. Kontrakt je stavový: kurzor `changes` vráti posledný stav
  zmenených zápasov, takže viac tikov medzi dvoma čítaniami je jedna zmena (nie dôkaz medzistavov). Nezmenené
  trhy sa neparsujú ani nevalidujú znova (vyrovnávacia pamäť podľa surového tvaru).
- **Kontinuita**: hub drží kurzor `(epoch, seq)` na každý zdroj a dávky aplikuje do `OddsStore` dráhy
  (rovnaké pravidlá použiteľnosti ako scanner). Medzera alebo odmietnutá dávka → záznam „medzera“, zdroj
  nepoužiteľný, ďalšie čítanie je snímka. Nová epocha (reštart zberača) → záznam „resynchronizácia“ a zmeny
  voči poslednému známemu stavu označené `rs`. Rozdiel hodín nad `MAX_CLOCK_SKEW_SEC` → zdroj nepoužiteľný.
- **Kanál zmien**: `Tracker` porovnáva po sebe idúce stavy zápasu (kontrakt je stavový). Druhy: nový/odstránený
  zápas, stav, skóre, LIVE, nový/odstránený/pozastavený/znovu otvorený/redefinovaný trh, nový/odstránený výber,
  rast/pokles/stiahnutie kurzu, udalosti zdroja. Zmena významu (`semantics`, `type_id`, názov) pod tým istým ID
  je redefinícia – nikdy sa nevykreslí ako pohyb kurzu. Úvodná snímka je jeden súhrnný záznam.
- **SSE** `/api/stream?bk&epoch&after` – prúd jednej stávkovky, len nové záznamy (`id` = seq dráhy). Prehliadač
  pri výpadku pokračuje cez `Last-Event-ID` a server dočíta zmeškané záznamy z disku. Pri dlhom výpadku (viac ako
  2 000 záznamov) alebo ak záznamy medzičasom zmazala retencia, server pošle `gap` a klient ponúkne „Načítať
  staršie“ (stránkovanie `/api/feed?bk&before&limit&kinds&sp&live&fid&src`). Epocha kanála je uložená v histórii,
  takže reštart inšpektora ju nemení; iná epocha znamená zmazanú alebo vymenenú históriu.
- **Prehliadač**: posledných 1 500 záznamov na stávkovku (po „Načítať staršie“ max. 5 000), staršie z disku na
  požiadanie aj s filtrami. Kým je kanál pozastavený alebo odrolovaný nižšie, zoznam sa nemení (živý tok by
  odrezal práve čítané staršie záznamy); návrat hore načíta najnovšiu stranu z histórie. Prepnutie záložky
  nezahodí kanál, filtre ani navigáciu stávkovky; po návrate sa dočíta, čo pribudlo. Nové riadky sa vkladajú
  dávkovo raz za snímku obrazovky.
- **Detail zápasu**: aktuálne trhy zoskupené podľa významu, filter a vyhľadávanie, predchádzajúci kurz len ak
  bol skutočne pozorovaný, vek kurzu (počíta prehliadač, korekcia na hodiny servera), „Nové“ 120 s od
  pozorovania inšpektorom, „Pozastavené (zdroj)“ vs. „neaktuálny (odvodené)“ podľa `max_age`, odstránené trhy
  a výbery ešte 30 min ako „odstránené“. Spodné karty: zmeny zápasu (z histórie na disku, staršie na požiadanie),
  normalizácia a arbitráž (`bridge.describe`),
  identita a časy, surový zápas v tvare kontraktu.
- **Odkaz na stávkovku**: len `Fixture.url` od zdroja. Ak chýba, zobrazí sa hlavná stránka z `BookmakerInfo.site`
  s vysvetlením, inak nič. Odkazy sa nikdy neskladajú.
- **Arbitráž**: len ručne tlačidlom, ak majú aspoň dve rôzne overené rodiny (`Hub.family`) dostupný zdroj.
  Spoločný vstup je aktuálny, súvislý export (`resolve.py`). Overené identity prechádzajú rovnakou
  publikačnou bránou ako scanner. Diagnostická vetva beží iba tu: obe strany musia sedieť
  samostatne, orientácia musí byť jednoznačná a všetci členovia musia tvoriť úplnú skupinu
  bez konkurenta a bez rozporu. Pri úplných nohách sa dá ukázať podmienený rozpis vkladov.
  Neoverená identita ani neznáme vyhodnotenie trhu neumožnia akčný odkaz alebo tvrdenie o garantovanom zisku.
  Skóre 100 je vyhradené aktuálne overenej identite. Pod 100 sa hodnotí slabšia strana, súťaž,
  čas, klasifikácia, zdroj a referenčné dôkazy. Skrátený zápis klubu („Marseille“ – „Olympique Marseille“)
  je slabší dôkaz (70), spoločné výrazné slovo ešte slabší; iná značka družstva (B, II, ženy, U19) pri slabej
  zhode nikdy. Spoločná auditovaná kotva nahradí chýbajúcu zhodu jedného mena, ale skóre ostane nízke.
  Hlavička tretej rodiny bez exportovaných kurzov skupinu iba potvrdí. Karta zobrazuje najslabšiu dvojicu
  vybraných natívnych nôh. Skóre je heuristika, nie meraná pravdepodobnosť správnosti.
  **Minimálna istota párovania (%)** je inkluzívny filter 0–100, predvolene 80, uložený v prehliadači.
  Mení iba zobrazenie. Panel vypisuje prípadné obmedzenie prehľadávania kandidátov a kde vypadli:
  zamietnuté skupiny (rozsudok „iný zápas“, iná nejednoznačná hlavička, konflikt kotvy/inštancie),
  kandidáti nad minimálnou maržou, zmena hlavičiek počas behu a neplatná natívna cena.
  Diagnostický riadok zneplatní zmena hlavičky jeho vlastných natívnych zápasov (alebo revízie registra);
  nový či zmenený iný zápas v ponuke sa započíta až v ďalšom behu. Predtým ho zneplatnila každá zmena
  hlavičky v ktorejkoľvek stávkovke, takže v produkcii (30. 11. 2026) vypadli všetky diagnostické riadky
  približne v každom druhom behu aj pri každom obnovení zobrazenia.
  Aktívna karta oddeľuje predbežný výpočet od potvrdených kurzov. ROI vychádza z najnižšej
  výplaty po zaokrúhlení vkladov. „Overiť kurzy“ je určené pre PREMATCH, nie pre históriu.
  Na odporúčanie vkladu treba zisk aspoň jeden celý cent aj pri najhoršom výsledku
  a splnený aktívny limit ROI príslušného hľadania, vrátane LIVE. Nulový ani záporný
  limit z prehry či návratnosti bez zisku neurobí príležitosť.
  Výnos pri neoverených pravidlách vyhodnotenia je iba odhad, aj keď presahuje limit.
  Nové hľadanie bez vlastného limitu používa nastavené minimum, nie limit z predošlého behu.
  Neúspech neposúva čas posledného potvrdenia. Experimentálne profily naďalej fungujú mimo hlavného rozhrania.

### História príležitostí

Po otvorení záložky **Arbitráž** sa automaticky zobrazí 20 najnovších príležitostí.
Tlačidlo **Načítať staršie príležitosti** pridá ďalšiu stranu; filtre hľadajú v celom
archíve, nielen v načítaných kartách. Nové záznamy sa dopĺňajú bez ručnej obnovy.
Karta ukazuje uložený zápas, súťaž, trh, kurzy, vklady a výsledok výpočtu, ak sú
k dispozícii. Aj aktívny stav v histórii opisuje uložené pozorovanie, nie ponuku na
stávku. Podrobný priebeh epizód zostáva uložený, ale nie je súčasťou zoznamu.

Jedna kombinácia presných natívnych nôh môže mať viac epizód. Archív zachová prvý a posledný známy
stav epizódy a prechody medzi stavmi; historický vklad nie je pokyn na stávku. Reštart producenta
ukončí jeho nedokončené epizódy ako prerušené, nie ako potvrdené ani ako preukázateľne expirované.
Pri aktualizácii archívu sa z prerušených záznamov odstráni nesprávny dôvod expirácie či zamietnutia.
Ak sa posledná snímka nedá prečítať, migrácia nesmie odstrániť zachovanú staršiu projekciu.
Už zmazané snímky vie obnoviť iba záloha, ktorá ich ešte obsahuje.
Zmena kurzu alebo vkladu pre konkrétny výber sa archivuje aj pri nezmenenom celkovom ROI.
Overenie identity zápasu nie je overením publikácie. Kladné rozhodnutie o publikácii sa zaznamenáva až
za publikačným filtrom Scannera; pri starších záznamoch bez tohto údaja je výsledok neznámy.
Staré záznamy sa importujú z dostupných dát. Už zmazané alebo nikdy nezaznamenané nálezy nemožno obnoviť.
Počas jednej epizódy zostáva čas jej začiatku rovnaký aj v staršom pohľade `opps`.
Neskoro doručená staršia snímka nesmie vrátiť kurz ani zisk späť v žiadnom z oboch pohľadov.
Uzavretá epizóda je nemenná: neskoršie ceny ani potvrdenia ju nikdy nemenia a jej `last_seen` nikdy
nepresiahne čas ukončenia. Blokovaná detekcia pred aktívnou epizódou je samostatný terminálny
predbežný záznam. Pri rovnakom nepretržitom blokovaní sa zápis neopakuje. Zmena dôvodu,
zisku, predbežného stavu alebo kurzov založí novú epizódu v čase jej detekcie.
Ak uloženie zlyhá, celá dávka sa vráti späť pred sprístupnením spojenia ďalšiemu vláknu.

Inspector používa `SUREBET_ARB_HISTORY_DB`, inak `arb_history.sqlite3` vo svojom adresári histórie.
Pri výpadku spoločného archívu Inspector uchováva zmeny príležitostí aj stav behov vo vlastnej fronte
`--history-dir/inspector-arb-pending.sqlite3`. Zápisy prehrá v poradí aj bez spustenia nového hľadania.
Karta Arbitráž rozlišuje meškajúcu históriu od zlyhania bezpečného uloženia. Ak nie je možné zapísať
ani do fronty, **nereštartujte Inspector**: neuložené zmeny v pamäti neprežijú ukončenie procesu.
Inspector vtedy pozastaví nové hľadanie, ale už prijaté zmeny ponechá vo fronte a ďalej skúša zápis.
Kým sú zmeny iba v pamäti, odmietne aj úpravu profilov, porovnania či nahlásenie nesprávneho páru.
Po odmietnutí sa profil ani fronta na kontrolu nezmenia; akciu zopakujte po obnove zápisu.
To neplatí pre poruchu **po prijatí** hlásenia: pôvodné hlásenie (presná príležitosť, natívne
eventy, epizóda a odtlačok) sa najprv trvalo uloží do journalu
(`<registry>.incorrect-match-journal.sqlite3`, WAL, `synchronous=FULL`), až potom prebehne
zákaz páru a terminálny zápis histórie; Review Queue je posledný krok. Ak Review Queue zlyhá
(napr. je zamknutá), zákaz a archív nie sú stratené: hlásenie je v journale čiastočné
(`status=partial`). Karta Arbitráž vtedy ponúkne bezpečné znovuposlanie toho istého kľúča —
server ho deterministicky prehrá z journalu (rovnaký `report_id`/`review_id`, bez druhého
zákazu, bez druhého review riadku, bez invalidácie nástupnickej epizódy) aj po prune dráhy
alebo reštarte Inspectora. Po úspešnom nakopnutí fronty hlásenie zopakujte; odpoveď je `200`
len pri `status=complete`, inak `503` (retryable) alebo `502` (nerecoverable). Bežné čítanie
stavu (`GET /api/arb`) samo nenahlasuje ani neprepisuje terminál: POST incorrect-match nevracia
`state`, takže nevynucuje revalidáciu aktívnych riadkov ako vedľajší efekt.
Ak proces spadne po uložení intentu, ale pred terminálnym zápisom histórie,
pri štarte sa najprv prehrá terminál originálnej transakcie a až potom
generický interrupted recovery marker (`ArchiveWriter` gate + probe
`has_unarchived`; chyba probe = fail-closed). Review-pending riadok
(archív už zapísaný) recovery neblokuje. Gate pri štarte okamžite zaregistruje
marker za riadky predošlého procesu; kým drží, aplikujú sa len tie a terminály
originálnej transakcie — nové zápisy len čakajú vo fronte za markerom. Po
uvoľnení gate sa journal už znovu nedrenážuje (žiadny busy-retry šum) a
periodický replay len flushuje frontu; terminál ostáva v pending fronte aj
pri dočasne nedostupnej histórii a operátorovo `rejected` nikdy neprepíše
generické `interrupted`.
Lokálny pending token v prehliadači (`localStorage`, len `{key, report_id, episode_since,
attempt_id, reason, label, since}` — bez natívnych eventov ani snímky príležitosti)
sa uloží **pred prvým odoslaním vrátane operátorovho dôvodu** (reason z promptu) a
prežije refresh, prune karty aj stratenú odpoveď ešte pred vznikom journal riadku:
viaže retry na presnú epizódu (`episode_since` z karty + stabilné `attempt_id` zo
zadania operátora) a retry odošle ten istý dôvod znova. Server preposiela obe hodnoty
do journalu; retry bez `report_id` ide cez `(key, episode_since)`/`attempt_id` lookup
na pôvodný riadok — nikdy nevytvorí nový report pre nástupcu a nikdy neklesne na
naked-key. Token sa odstráni podľa `attempt_id` až pri potvrdenom `200 complete`
(aj keď odpoveď dodá nový `report_id`); `404` (riadok pre daný attempt/epizódu
neexistuje) ho odstráni ako bez-efektný, zatiaľ čo `409` na replayi token
**zachová** (journal mohol vzniknúť, dokázanie neprítomnosti riadka nemožno predpokladať).
Serverová `400 episode_mismatch` (stale epizóda alebo nesúvisiaci
`report_id`/`attempt_id` pre túto epizódu) je **terminálna**: server odmietol pred
akýmkoľvek efektom — žiadny nový journal riadok, žiadna zmena nástupnika. UI vtedy
odstráni len token tejto epizódy a v baneri pomenúva `HTTP 400: episode_mismatch`
a to, že nástupca nebol dotknutý; token sa nesmie opakovane posielať. Rovnaký
`report_id` dosiahnutý cez rôzne `attempt_id` je jeden report: tokeny sa zlúčia
(zhoda podľa `report_id` má prednosť pred `attempt_id`) a úspech odstráni všetky
jeho kópie; staré úložisko s duplicitnými tokenmi deduplikuje pri načítaní.
`episode_since <= 0`, nečíselná/bool/nefinite hodnota je na serveri `400` — nikdy tichý
fallback na naked key. Ak je `localStorage` nedostupné (zablokované/kvóta), token
žije len v pamäti stránky: baner a výsledné správy to hovoria poctivo
(„token zostáva len v pamäti stránky (po obnovení stránky sa stratí)“) a po obnovení
stránky token mizne; trvalé hlásenie potom treba zadať znova. Keď úložisko funguje,
baner hovorí „token zostáva uložený“ a token prežije aj refresh. Samotná periodická
aktualizácia UI (`GET /api/arb`) nikdy nedokončuje ani nemaže pending hlásenie —
dokončenie potvrdzuje len odpoveď POSTu.

Tabuľka výsledkov POSTu pre lokálny token (handler v `app.js`):

| Odpoveď | Token | Správa operátorovi |
|---|---|---|
| `200` + `status=complete` | odstráni sa | „Nesprávna zhoda nahlásená“ / „Čakajúce hlásenie dokončené“ |
| `400` `episode_mismatch` / `episode_since` / `key_required` | odstráni sa (terminálna validácia pred efektom; nástupca nedotknutý) | „HTTP 400: … server odmietol pred akýmkoľvek efektom … Nástupca nebol dotknutý“ |
| iná `400` | **zachová sa** | „Hlásenie stále čaká“ — dá sa opakovať |
| `404` report/opportunity | odstráni sa (riadok pre danú epizódu neexistuje) | „Hlásenie pre túto epizódu sa nenašlo … Nástupca nebol dotknutý“ |
| `409` archive gate | zachová sa | „token zostáva uložený / len v pamäti stránky“ podľa stavu úložiska |
| `502`/`503` retryable partial | zachová sa | confirm/spätná väzba rešpektuje volatilitu — pri nedostupnom úložisku nikdy nesľubuje prežitie refreshu |
| sieťová chyba (fetch hodí) | zachová sa s dôvodom | „token (pred odoslaním) zostáva len v pamäti / uložený“ +

Dočasné zlyhanie **čítania** `localStorage` (odlišné od zlyhania zápisu) tokeny
nemaže: načítanie spadne späť na pamäťovú kópiu a označí stav dirty; po obnovení
čítania sa disk a pamäť zlejú — tokeny vymazané v pamäti nevstanú z disku späť
a tokeny existujúce len na disku sa nestratia (operátor ich môže zrušiť lokálne).
Dirty ostáva, kým pamäť presne nezodpovedá disku po úspešnom zápise; dovtedy
baner hovorí o pamäti stránky, nie o trvalom uložení.
Počas zápisu čakajú aj zmeny stavu a zápisy archívu.
Obnovte právo zápisu alebo voľné miesto. Po uložení zmien môžete hľadanie znova spustiť.
Riadne ukončenie čaká na presun zmien z pamäte na disk; vynútené ukončenie túto ochranu obíde.
Pri zálohe alebo návrate na staršie vydanie zachovajte aj túto SQLite databázu s čakajúcimi zápismi;
staršia verzia ju sama neprehrá.
Scanner zapisuje iba pri nastavenej `SUREBET_ARB_HISTORY_DB` a pripojených volaniach `detected` pred
publikačným filtrom a `decided` po ňom. Oba procesy potrebujú právo zápisu do adresára spoločnej
databázy vrátane súborov SQLite WAL. Pri zlyhaní zápisu Scanner použije `arb-history-pending.sqlite3`
vo svojom pracovnom adresári. Ak nemožno zapísať ani tam, dávky detekcie a rozhodnutia už prijatého
skenu zostávajú v poradí v RAM. Pred novým PREMATCH aj LIVE skenom musí `scan_once` zavolať
`scan_admissible()`: pokúsi sa o obnovu a odmietne ďalší sken, kým zostáva neuložená dávka.
Brána počíta s jedným skenom PREMATCH a jedným LIVE naraz. Nevyhradzuje jedno spoločné miesto:
obidva už prijaté skeny môžu dokončiť svoje `detected` aj `decided` (najviac štyri dávky).
Pridanie ďalších súbežných producentov vyžaduje znovu overiť kapacitu RAM a prijímanie skenov.
`history_health()` rozlišuje čakanie na disku, ohrozené údaje v RAM a známe straty. **Pri dávkach
iba v RAM nereštartujte Scanner**: po páde nemožno ich počet spätne spoľahlivo zistiť.
Zálohujte spoločnú DB aj nerozobratú frontu konzistentnou SQLite zálohou.
Poškodená dávka zostane vo fronte v tabuľke `quarantine` s pôvodným obsahom a dôvodom; neblokuje
ďalšie dávky. Pri dočasnej nedostupnosti archívu zostávajú nespracované dávky v `pending`.

Rezerva voľného miesta sa posudzuje na zväzku príslušnej databázy. Pri nedostatku miesta sa odloží
aj potvrdenie vymazaním z fronty: SQLite môže zapisovať do žurnálu i pri `DELETE`. Cieľová databáza
aj fronty používajú `synchronous=FULL`; trvácnosť pri strate napájania závisí aj od úložiska.
Identifikátory aplikovaných dávok (`history_replays`) sa automaticky nemažú: aj stará obnovená
fronta musí rozpoznať už zapísanú dávku. Na dočasnej databáze s 4 KiB stránkami zväčšilo
50 000 identifikátorov databázu po checkpointe o 4 710 400 B (~94 B/dávku, bez dát príležitostí).

## Kvalita zberu

**Prevádzka → Kvalita zberu** porovnáva stávkovky, zdroje a fázy oddelene. Súčet medzi zdrojmi
by mohol rátať tú istú ponuku dvakrát. `0` je nameraná nula, `—` chýbajúci údaj; pasívny zdroj
nemá vlastné HTTP tempo. Zastarané, vypnuté a blokované zdroje majú vlastný stav.

V `/api/ops` je `quality.rows[].freshness.market.expired_classified` podmnožina `expired`: otvorené klasifikované trhy s ponúkaným výberom a známym časom starším než ich TTL. Nie je to počet výberov ani rozhodnutie o publikovaní.

| Metrika | Význam |
|---|---|
| Čerstvosť | Vek `Market.confirmed_at` alebo zdedeného `Fixture.confirmed_at`, nie čas exportu ani ingestu. Výbery dedia čas a maximálny vek trhu; kontrakt nemá vlastný čas výberu. Zápas je taký starý ako jeho najstarší ponúkaný trh, expirovaný pri expirácii ktoréhokoľvek ponúkaného trhu. Pri chýbajúcom veku trhu vek zápasu nie je známy. |
| Rozdelenie veku | Ponúkané položky, nie pozastavené alebo odstránené. Kvantily sú horné hrany histogramu známych vekov (krok do 2 s do 10 min, 30 s do hodiny a 60 s do dňa; nad dňom hornú hranicu určuje maximum); maximum je priame meranie. Percentá čerstvých a expirovaných používajú iba položky so známou expiráciou, neznáme sa počítajú zvlášť. |
| Pokrytie | Úplný, čiastočný alebo neznámy detail podľa deklarácie zdroja a validácie. Percento úplných sa zobrazí len pri známej úplnej základni bez chýbajúcich položiek. Disciplíny a neprázdne názvy súťaží pochádzajú z prijatých zápasov. |
| Plánovač | Fortuna: dostupné počty natívneho prechodu a dlžné zápasy, nie čas domnelého úplného cyklu. Tipos: posledný **pozorovaný** dokončený zdravý hromadný prechod. Nike: zoznam, reťazce stránkovania a plán zápasov. Stake: dlžné **turnaje**, nie zápasy. Pasívnym zdrojom sa úplný katalóg ani cyklus nepredpokladá. |
| Tok zmien | Priemer na minútu za uzavretých 1/5/60 súvislých minút príjmu. Pohyb ceny vyžaduje ten istý ponúkaný výber a novšie potvrdenie; potvrdenie nezmenenej ceny ide zvlášť. Prvá snímka, resync, duplikát ani metadáta nevytvárajú pohyb. Samotná neprítomnosť položky v čiastočnom detaile nie je stiahnutie. Pri výpadku alebo bez celého okna je údaj neznámy. |
| Výťažnosť HTTP | Existujúca adaptívna telemetria bez zmien limitov. Bajty sú zmerané bajty tela na požiadavku, nie sieťové bajty. Počty potvrdených výberov, zmien a obnov na požiadavku sú intervalové odhady iba z časovo zladených kumulatívnych počítadiel natívnych zdrojov; bez spoločnej metriky zostanú prázdne. „Obnovený zápas“ vyžaduje nový úplný detail, nie potvrdenie jedného trhu. |
| Zdroje | CPU hostiteľa a sieť z rozdielov počítadiel; RAM hostiteľa = celková mínus dostupná. CPU/RAM služieb z existujúceho monitora. Prehliadač, gateway, Inspector, scanner a hostiteľ sú zdieľané, nie náklady jednej stávkovky. Príjem ukazuje priemer na dávku, fronty aj rozpracovaný zápis a spätný tlak. |

Natívne HTTP počítadlá sa pripájajú ku konkrétnemu exportu cez `--ops-export MENO=URL`;
bez väzby ostáva výťažnosť neznáma. Návrat položky po čiastočnom detaile sa nepočíta ako prírastok.

Hĺbková agregácia číta z existujúceho úložiska prúdov raz za minútu, nie pri každom `/api/ops`.
`/api/quality/history?minutes=15|60|360|1440` vracia čas prvej vzorky a počet získaných/očakávaných
minút. Ukladá iba agregáty (max. 1 440 minút po 32 KiB komprimovaných dát, najviac 45 MiB dát
plus SQLite réžia). Pri dlhom rozsahu používa poslednú dostupnú vzorku v 3/10-minútovom úseku,
nie interpoláciu. Pri nedostatku voľného miesta sa nevytvárajú vzorky. Pred nasadením serverovej
časti história nevzniká; starší server zobrazí iba porovnanie dostupných prevádzkových metrík.

Sekcia **Prenos dát** ukazuje sieťový prenos zberačov po stávkovkách (natívne HTTP aj prehliadačové
karty, 1 h až 30 dní); metódy merania, obmedzenia a úložisko sú v `docs/bandwidth-monitoring.md`.

## Uchovávanie dát

| Čo | Limit |
|---|---|
| História zmien (disk) | SQLite (WAL) súbor na stávkovku v `--history-dir`; `--retain-days` (30 dní) a `--retain-mb` (10 240 MB) platia pre každú stávkovku zvlášť – najstaršie záznamy tej stávkovky sa mažú raz za minútu |
| Kanál v pamäti servera | 5 000 posledných záznamov na stávkovku (rýchly prúd; staršie sa čítajú z disku) |
| Zápis na disk | dávkovo každých 0,25 s; pri 100 000 nezapísaných záznamoch čítanie tej stávkovky počká (spätný tlak), pri 200 000 sa ďalšie nezapíšu (diera v histórii, živý kanál beží) – strop RAM ~100–200 MB na stávkovku |
| Kanál v prehliadači | 1 500 záznamov na stávkovku, po „Načítať staršie“ max. 5 000 |
| Odstránené zápasy, trhy a výbery | 30 min, max. 300 trhov na zápas |
| Zmeny jedného zápasu v detaile | 200 na stránku, staršie z disku |
| Arbitrážne príležitosti | Trvalý archív epizód; lehota zobrazenia v pamäti ani retencia kanála kurzov ho nemažú |
| Prenos dát zberačov | `collection-quality.sqlite`: minútové riadky 2 dni, 15-minútové 35 dní (≈ 0,8 MB na zdroj) |

### Ako sa skladajú dni a MB

Platí limit, ktorý nastane **skôr**. Najprv sa zmaže všetko staršie ako `--retain-days`; ak je potom súbor
stávkovky stále nad `--retain-mb`, zmažú sa jej najstaršie záznamy až na 90 % limitu a uvoľnené stránky sa
vrátia systému (`incremental_vacuum`, skrátenie WAL) – súbor sa na disku naozaj zmenší. Iné stávkovky sa
tým nikdy nemenia: každá má vlastný súbor a vlastný limit, takže hlučná LIVE stávkovka nevytlačí históriu
pokojnej. Keď limit MB zmaže záznamy mladšie ako `--retain-days`, inšpektor to raz za hodinu zapíše do logu
(„limit … MB zmazal záznamy skôr ako po … dňoch – história siaha len … h dozadu“) a karta **Diagnostika**
ukáže skutočnú dĺžku histórie namiesto 30 dní. Obidva limity sa dajú vypnúť hodnotou 0.
Keďže sa maže raz za minútu, súbor môže limit krátko prekročiť o prírastok jednej minúty (+ WAL do ďalšieho
mazania); pri 700 zmenách/s je to ~8 MB.

Záznam zaberá na disku **~170–210 B** vrátane indexov (JSON je komprimovaný zlib so slovníkom natrénovaným
na dátach tej stávkovky, pomer 4–8×; namerané na záznamoch Fortuny, Tipsportu a ukážkových dát; predtým
0,4–0,5 kB). Dĺžka histórie pri 210 B/záznam a predvolených limitoch:

| Zmien za sekundu (jedna stávkovka) | Disk za deň | Skutočná história | Disk spolu |
|---|---|---|---|
| 1 (pokojný prematch) | 17 MB | 30 dní (limit dní) | 0,5 GB |
| 5 | 87 MB | 30 dní | 2,5 GB |
| 10 (napr. LIVE detail TIPOS, ~8 /s) | 173 MB | 30 dní | 5,1 GB |
| 20 | 346 MB | ~29,6 dňa (hranica, od ~19,7 /s rozhoduje MB) | 10 GB |
| 50 | 865 MB | ~11,8 dňa (limit MB) | 10 GB |
| 100 | 1,7 GB | ~5,9 dňa | 10 GB |
| 200 | 3,5 GB | ~3 dni | 10 GB |
| 700 (syntetická záťaž LIVE) | 12 GB | ~19 h | 10 GB |

Diagnostika ukazuje skutočnú veľkosť záznamu a rýchlosť každej stávkovky a z nich odhad, kedy limit MB
začne mazať. Dlhšiu históriu hlučnej stávkovky dá vyšší `--retain-mb`; disk spolu = súčet limitov stávkoviek.

### Málo miesta na disku

Ak voľné miesto na disku klesne pod `--min-free-mb`, história danej stávkovky sa prestane zapisovať
(rezerva chráni systém a iné procesy); **nič sa kvôli tomu nemaže** – ani tej stávkovky, ani iných.
Živý kanál, detail a arbitráž bežia ďalej. Nezapísaný úsek sa uloží ako diera: čítanie histórie aj SSE ho
ohlási ako stratu, nič nedomýšľa. Zápis sa obnoví, keď je voľných aspoň rezerva + 256 MB. Diagnostika
ukazuje „Zápis histórie pozastavený“, voľné MB a počet chýbajúcich záznamov; pri štarte inšpektor varuje, ak
je voľné miesto nad rezervou menšie ako `--retain-mb`. Chyba zápisu (napr. plný disk) dávku vráti do fronty.

Po reštarte inšpektora história zostáva a číslovanie pokračuje. Aktuálny stav sa načíta novou snímkou
z exportov a porovná sa len so stavom po tejto snímke: zmeny počas vypnutia inšpektora nie sú známe a úvodný
záznam to výslovne uvádza. História nikdy nie je zdrojom aktuálnych kurzov.

## Obmedzenia

- Stavový kontrakt: medzi dvoma čítaniami (0,2–1 s) sa viac tikov toho istého kurzu zlúči do jednej zmeny.
- Čas „Nové“ je čas pozorovania zberačom (`observed_at`), resp. inšpektorom; nie je to čas, keď trh vypísala
  stávkovka.
- Ručná arbitráž nepoužíva stavový LIVE filter scannera (`main._live_filter`: pauza po góle a pod.), preto môže
  ukázať LIVE príležitosť, ktorú by scanner neposlal.
- Pozorovania inšpektora nie sú nezávislý dôkaz správnosti kurzu ani pravidiel trhu. Overenie: tlačidlo
  „Otvoriť u stávkovky“ a porovnanie so stránkou, prípadne nezávislý záznam.
- Inšpektor počúva len na localhoste (kontrola `Host`, POST len s rovnakým `Origin`); nemá prihlasovanie.
