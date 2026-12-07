# NikeSK – integrácia

Adaptér: `surebet/bookmakers/nike/` · identita kurzov `NikeSK` (rodina `Nike`) · web https://www.nike.sk/
PREMATCH zber je nasadený cez `tools/bet365-cdp/nike.mjs` → `surebet/cdp_gateway` → `/odds/v1`.
Vývoj `feat/nike-prematch-freshness` vychádza z produkčnej revízie brány `94223a52ead0`;
`feat/nike-ingestion` je iba referencia s odlišným klientom. Rozsah overenia je v `VERIFICATION.md`.

## Čo adaptér zbiera

Anonymná PREMATCH ponuka NikéOne JSON API: športy, súťaže, zápasy, stávky a výbery vrátane
zamknutých, promo a neklasifikovaných trhov. `collect_all` zachová každý vrátený trh a výber.
`mapping.RULES` dáva sémantiku len doloženým trhom v siedmich športoch; ostatné ostanú v kontrakte
s `semantics=None` a `note`. Zoznam pravidiel a dôkazov je v `COVERAGE.md`.

LIVE sa v tejto ceste nezbiera (`INFO.live=False`): CDP zberač `nike.mjs` číta len PREMATCH endpointy
(`live=false&prematch=true`). LIVE push/REST vetva žije iba na `feat/nike-ingestion`.

## Objavovanie zápasov a trhov

Katalóg menu objavuje zberač **z vlastného katalógu stránky**: `GET /api-gw/nikeone/v1/init-data/portal`
(verejný endpoint, ktorý si web sám načítava; rovnaký zdroj ako natívna vetva `prematch.py`) a z neho
koreňové položky `menu.items[]` s `slug` + `sportId` (na zázname z 18. 11. 2026 to je 32 športových menu:
`/futbal`, `/hokej`, `/tenis`, `/basketbal`, `/hadzana`, `/volejbal`, `/stolny-tenis`, `/sipky`, esport hry
`/counter-strike`, `/dota-2`…). Katalóg sa obnovuje raz za 10 minút; keď nepríde (HTTP chyba, blok),
platí **záložný zoznam**: `nike_menus` z `config.json`, inak archívny zoznam `MENUS`
(`tools/bet365-cdp/nike.mjs`; futbal, hokej, tenis, basketbal, hádzaná, volejbal, stolný tenis + šesť
esport hier). Zberač prechádza koreňové menu. Nie je overené, že nahrádza všetky ligové menu.

Objavovanie má počas kola vyhradenú časť kapacity. Zberač pokračuje v rozpracovaných reťazcoch a
rotuje medzi nimi; pomalá strana nepreruší obnovu detailov. Pri veľkej ponuke je celý prechod stále
dlhší než jedno kolo. Počet prejdených strán a dôvod konca každého reťazca hlási bráne.

Reťazec = kalendárny deň × športové menu (`days(now, hours)`, predvolene 32 h). Zberač posiela
`GET /api-gw/nikeone/v1/boxes/search/portal?...&order=<maxBoxOrder>&limit=100`. Len natívne
`hasMoreBets: false` je koniec `done`. Chýbajúci/nezmyselný údaj, neplatný alebo zopakovaný
kurzor, chyba a strop 40 strán znamenajú neúplný reťazec. `collect_all: true` posiela surové telo.

Každá strana zoznamu nesie v URL diagnostické značky pre bránu (do požiadavky na Niké nejdú):
`pass` (jeden prechod katalógom), `pass_started_at` (začiatok prechodu v jednotkách `captured_at`),
`page` (poradie strany v reťazci), `chains` (koľko reťazcov prechod má) a na poslednej strane reťazca
`end` (dôvod konca). Prechod sa smie rozdeliť medzi kolá (`ceil(rate × roundSec / 3)` strán na kolo),
ale `pass` ani `pass_started_at` sa v ňom nemenia – brána skladá strany jedného prechodu. Detaily idú na
`GET /api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=<id>`.

Package `cdp_source.py` z toho skladá tri druhy vstupov:

- **katalóg** (`init-data/portal`) = deklarácia ponuky: koreňové menu so `sportId`. Nemerí sa z nej
  úplnosť, ale čo posledný prechod zozbieral – `status()["menus_declared"]` vs `menus_listed`,
  `pages` (strany per menu) a `ends` (dôvody konca reťazcov).
- **zoznam** (`boxes/search/portal`) = objav: zápas + jeho bety z tej istej stránky. Zápas sa publikuje
  ako `complete=False` (bez sémantiky) – stránka nie je úplný detail. Zápas z menu, ktoré sa v `mapping.py`
  nepozná (napr. nová esport hra), sa **zbiera** s `sport=None` a trhmi bez sémantiky.
- **detail** (`boxes/extended/sport-event-id`) = ceny: `complete=True` práve vtedy, keď sa počet stávok
  zhoduje s natívnym `betCount`, každá stávka má identitu aj aspoň jeden tip a event nie je `isLive`.
  Neznámy tvar (`selectionGrid` chýba) zápas nezruší, ale `complete` ostane `False`.

**Odstraňovanie.** Brána vyžaduje deklarovaný počet reťazcov, všetky strany bez diery, konzistentné
odkazy z boxov na stávky a natívne potvrdený koniec každého reťazca. Neprítomnosť sa týka iba zápasov
z presne prejdeného dňa a koreňového menu. Detail potvrdený od začiatku prechodu má prednosť.
Z neúplného, chybového alebo nedatovaného prechodu sa nemaže.

**Obnova.** `plan.detail` má riadky `[id, target, prior, start, due_keys, detail_at]`; prvé štyri polia
aj `wanted` ostávajú kompatibilné so starším automatom. `due_keys` počíta potenciálne použiteľné
kľúče, ktorým do 15 s vyprší vlastné potvrdenie. Rovnaký kľúč sa nepočíta dvakrát; nepoužíva sa
zoznam vybraných športov. Cena zo zoznamu odloží termín iba pri trhu, ktorý skutočne potvrdila.
Identita, neexistencia páru a okamžitý zisk nie sú podmienky zberu.

Každý piaty slot pripadá najstaršiemu známemu detailu, ďalší prvému alebo zatiaľ neurčenému detailu,
ak čakajú. Zvyšok dá prednosť počtu kľúčov na obnovu, váženému podľa štartu (`6×` do hodiny,
`3×` do šiestich hodín, inak `1×`). Nepoužité sloty preberú ostatné skupiny. Obnova na pozadí má
podiel kapacity, nie pevný interval: pri 1 454 kandidátoch a 0,86 detailu/s vychádza
orientačný celý spravodlivý obeh do 141 min bez zlyhaní. Nový plán sa číta aj medzi detailmi.

Začaté zápasy sa neplánujú: `ingestion.bridge._fixture_reason` ich odmietne ako `started`, takže ich
detail by bol premárnená požiadavka (v katalógu ostávajú pre pokrytie; rovnaké pravidlo ako `doxxbet`).
Plán vynechá zápas, ktorý začne do `_START_MARGIN = 2 s`, a zberač ten istý test zopakuje pred
požiadavkou. `_start_of()` pri plánovaní vie prevziať novší štart z identitne zhodného zoznamu;
nový čas však nepredĺži platnosť cien z predchádzajúceho termínu.

## Transport a protokoly

`GET` na `https://www.nike.sk/api-gw/nikeone/v1/...` vykonáva otvorená karta v Chrome for Testing
(CDP `Runtime.evaluate` s `fetch` v kontexte stránky), nie samostatný HTTP klient. Zberač posiela
položky `{"url", "body": null, "data", "captured_at", "generation"}` na `POST /api/ingest` brány, gzip, hlavička
`X-Ingest-Token`. `collect_all: true` znamená **bez orezania** (`trimNike` sa nepoužije) – do brány ide
surové telo API, takže `cdp_source.py` vidí všetky trhy, nie len `KEEP` zoznam z `nike.mjs`.

V centrálnom režime rozhoduje `effective_ceiling_rps` z konfigurácie bookmakerov, nie starší `nike_hard_max_rps`
v konfigurácii automatu. Naučené tempo môže byť podstatne nižšie. Na produkčnej základni pred touto zmenou
(7. 12.) bol tvrdý strop 20/s, adaptívny strop 3/s, tempo 0,75/s. Nie sú to predvolené hodnoty.
HTTP 401/403/407/429 a overovacia výzva sú oddelené od dočasného pozastavenia regulátorom.
`__surebet_blocked` mení stav brány; automat skutočný zákaz sám neodstráni.

**Generácia a obnova (verzia s `ingest-nike-generation`).** Pred prvou navigáciou si producent cez
`POST /api/ingest-nike-generation` vyžiada nasledujúce číslo oproti plánu. Pri strate odpovede použije ten istý
identifikátor žiadosti, nevytvorí ďalší grant naslepo. Číslo platí len pre túto epizódu, vrátane údajov vo fronte,
stavových hlásení, prenosu a výsledkov cielenej revalidácie. Neoznačené ani staršie položky neobnovia ceny.
Na `sites.json` nepoužívať starý `surebetctl`, ktorý nezachová cudzie generácie.

Počas dočasného `backoff` ostáva karta otvorená, sieťový rozpočet nepovolí požiadavky a trhom neobnoví čas.
Po pauze sa obnoví tá istá epizóda. Skutočná strata karty vyžaduje novú generáciu a nové dáta.
`collector_state.nike_lifecycle` rozlišuje `paused`, `lost`, `reconnecting`, `recovering` a `ingesting`;
o použiteľnosti pre Scanner rozhoduje aj `source.usable` a vlastná expirácia každého trhu, nie samotný kontakt.

V novom pláne detailov je deviate pole `eligible_keys` počet výpočtovo vhodných kľúčov úplného detailu,
nie počet práve expirujúcich kľúčov (`due_keys`). Blízky vhodný zápas tak dostane častejšiu obnovu aj bez
overeného súpera z inej stávkovky. Overené prekrytie cieľový interval skracuje; podobnosť názvov nestačí.
Pri dostatočnom dopyte patrí jeden z piatich slotov najstaršiemu pozadiu vrátane splatných opakovaní
neúplného detailu a ďalší prvému detailu. Pred odoslaním sa splatnosť preverí oproti najnovšiemu plánu
a novšiemu lokálnemu detailu. Počet aktívnych pracovníkov závisí od nameranej odozvy a tempa;
konfigurovaný počet je strop. Cielené overenie a bežný detail tej istej udalosti zdieľajú jeden pool.

### push.nike.sk (LIVE) – čo je overené a čo by mala budúca integrácia použiť

LIVE kurzy Niké nejdú v `boxes/search/portal`; web ich číta z `push.nike.sk`. Táto vetva tam **neposiela
ani jeden request** a `INFO.live=False`.

- **Archív** (`assets/.../browser/nike.js`, `collectLive`): polling obyčajných snímok
  `GET https://push.nike.sk/snapshot?format=v2&path=<path>&ts=<ms>` z karty nike.sk (s cookie stránky),
  postupne `/n1/overview/sports/`, `/n1/overview<slug>/bets/<marketId>/` a `/n1/match/<id>/scoreboard/`
  (čas začiatku). Odpoveď je pole, ktorého prvok `[0][1]` je telo; trh sa hľadá v prvých štyroch
  stĺpcoch prehľadu a kurzor na trh sa cachuje hodinu. Je to snímkovanie, nie prúd – každý takt je nová
  požiadavka a medzi nimi sa zmena nedá zachytiť.
- **Natívna vetva** (`feat/nike-ingestion`, `push.py` + `live.py`): WS `wss://push.nike.sk/ws/push`,
  rámce `["", "H", seq]`, `["", "ACK", seq, topic]`, `["", "P", seq, topic, base64-CBOR]`; telo P je CBOR
  mapa s verziami a patchmi (`C`/`U`/`D`), sekvencia je fail-closed (opakovanie/medzera/neznámy tvar =
  `ProtocolError` a resync novej epochy). Odber tém `/n1/match/<id>/bets/portal/`, objav cez REST
  `/n1/live/matches/` a `/n1/overview/sports/`, snímka po ACK, potom delty.
- **Dôkazy zo záznamov:** `feat/nike-ingestion:fixtures/push.json` (jedna sanitizovaná sekvencia
  server→klient rámcov z HAR `log.entries[29]`: `H`, `ACK /n1/status/`, tri `P` pre
  `/n1/match/1019927448/bets/portal/` s pohybom 1.14/4.50 → 1.12/4.95) a `fixtures/live.json.gz`
  (telesá REST snímok prehľadu a dvoch detailov). Tie súbory v tejto vetve zámerne nie sú
  (`fixtures/README.md`); protokol je v nich dokázaný len pre **tie** rámce – nie je dôkaz, že sa
  sekvencia správa rovnako pri reštarte, zmene verzie alebo výpadku.
- **Odporúčanie:** budúca LIVE integrácia má prevziať `push.py` (a `live.py`) z natívnej vetvy, **nie**
  snímkovací kód archívu: prúd dá každú zmenu s verziou a stratí sa len to, čo povie sekvencia, kým
  snímkovanie vyžaduje odhad intervalu a zmenu medzi dvoma snímkami nevidí. Snímky z archívu ostávajú
  užitočné ako záložný objav (ktoré LIVE zápasy existujú a aké majú `startTime`).
- **Čo na LIVE treba ešte zmerať (NEOVERENÉ):** reálna WS epocha proti `push.nike.sk` (prijatie ACK,
  spojitosť `seq` aspoň 10 minút, dekódovanie CBOR vrátane `D`), telo `/n1/match/<id>/scoreboard/`
  pre čas začiatku, správanie pri 403/429/Cloudflare a pri reconnecte, a či kurz z P rámca sedí s
  kurzom z REST detailu v tom istom čase.
- **Aktuálny stav:** CDP cesta **neposkytuje žiadny LIVE**. URL `push.nike.sk` (aj `n1/...`) balík
  odmieta ako `unknown_url` – overuje to `test_rejections_never_raise`.

## Úvodný stav a priebežné aktualizácie

Brána drží jeden `OddsStore` pre všetky stránky; package dodáva dávky cez vlastný `BatchBuilder`
(`INFO.bookmaker`, `SOURCE="prematch"`). Prvá dávka je snapshot, ďalšie delty; `resync("prematch")`
vynúti nový snapshot (`builder.reset()`). Zápas sa vždy posiela celý.

Cena platí `PRE_MAX_AGE = 120 s` od `captured_at` odpovede, ktorá ju priniesla; `confirmed_at` je vždy
`captured_at` (čas fetchu v prehliadači), nikdy čas spracovania v Pythone. Po `max_age` cena z arbitráže
zmizne; `plan()` ju začne znovu chcieť. Starší capture, ktorý príde neskôr (requeue uploadu), ceny
neprepíše – platí `captured_at` (najnovší capture na zápas/detail).

**Čerstvosť a skladanie trhov.** Čerstvosť je na úrovni trhu (`Market.confirmed_at` = capture odpovede,
ktorá trh priniesla), nie celého zápasu: neúplná odpoveď obnoví len trhy, ktoré naozaj prišli, a ostatné
ostanú so svojím časom, takže po `max_age` vypršia samé. Kontrakt nemá čas na výbere, preto čiastočná
množina tipov nemá vlastný čas a nemôže posunúť potvrdenie celého trhu – taký trh sa neaktualizuje.

- **Úplný detail** (`betCount` sedí) je autoritatívny k svojmu času zachytenia; nesmie prepísať
  novšiu cenu alebo trh, ktorý priniesol novší katalóg.
- **Neúplný detail** (nesedí `betCount`, chýba `selectionGrid`) nemazá nič: trh s rovnakou natívnou
  identitou a definíciou (typ, sada tipov, význam) sa obnoví, ak nie je starší; trh, ktorý v odpovedi
  nie je, ostáva s pôvodným časom; `semantics=None` z neúplnej odpovede nikdy neprepíše dokázaný význam.
  Prvý neúplný detail pritom zachová trhy, ktoré prišli zo zoznamu pred ním (ostanú bez roly a so
  svojím časom).
- **Zoznam vedľa detailu** obnoví cenu a dostupnosť trhu s rovnakou definíciou (typ, tipy, `betParams`),
  pridá nový trh a doplní šport zo slugu, keď detail prišiel bez zoznamu. Dokázanú rolu ani význam
  nemení. `extra["detail_confirmed_at"]` odlišuje posledný detail od potvrdenia ceny v prehľade.
- Oneskorená dávka nesmie vrátiť cenu ani oživiť trh, ktorý odstránil novší úplný detail. Iná dvojica
  účastníkov pod tým istým `sportEventId` znamená iný zápas a trhy sa nemiešajú.
- Presun z novšieho identitne zhodného zoznamu obnoví plánovaný termín. Na návrat do výpočtu treba
  nový úplný detail, ktorý presun potvrdí. Konflikt účastníkov, súťaže či referencií táto oprava neruší.

## Prečo táto stratégia

**Rozhodovací záznam (browser exception).** Cieľ tejto vetvy je nasadiť **existujúcich zberačov
z main** (`tools/bet365-cdp/*.mjs`) na server spolu s bránou a inšpektorom; Niké je jednou z piatich
stránok, ktoré ten zberač obsluhuje. Preto je v tejto vetve zber browser-dependent zámerne.

Fakty, ktoré rozhodnutie podopierajú (a čo z nich nevyplýva):

- Natívny adaptér pre Niké **existuje** na vetve `feat/nike-ingestion` a je tam **zdokumentovaný ako
  funkčný anonymne** (`INTEGRATION.md`, `VERIFICATION.md` tej vetvy: NikeOne REST pre PREMATCH, push WS
  pre LIVE, bez prihlásenia). To je dôkaz, že natívna cesta je možná – nie že je v tejto vetve hotová.
- Vetva `feat/nike-ingestion` je **nezlúčený WIP** a má otvorenú otázku vyrovnania: Herný plán Niké
  účinný od 1. 7. 2025, §13.3 bod 5 – vrátenie TIP-u v kombinácii s istou výhrou. Kým to nie je
  písomne doriešené, natívna vetva nie je pripravená na produkčnú arbitráž.
- Zber cez CDP nepotrebuje nový protokolový klient ani nové pravidlá vyrovnania: číta tie isté JSON
  odpovede, ktoré už mapovanie pozná. Zmenšuje riziko a rozsah tejto vetvy.

**Ako sa prepne na natívny zber neskôr** (bez zmeny zvyšku scannera): keď bude `feat/nike-ingestion`
zlúčená a otázka §13.3 doriešená, `BOOKMAKERS=nike` + `INGEST_REMOTE` sa nahradí natívnym adaptérom –
`adapter.build()` vráti `NikeAdapter()` namiesto `RemoteAdapter`, `INFO.live` sa prepne na `True`,
`cdp_source.py` a záznam v `cdp_gateway --sites` sa odstránia. Konfigurácia scannera sa nemení.

## Znovupoužité spoločné komponenty

`surebet/ingestion/adapter.BatchBuilder` (epochy, snapshot/delta), `contract` (`Fixture`, `Market`,
`Selection`, `Semantics`, `Coverage`, `Health`), `wire.RemoteAdapter` na strane scannera a `bridge` do
arbitráže. Z vetvy `feat/nike-ingestion` je prevzaté `mapping.py` (pravidlá + dôkazy) a `prematch.py`
(klientská vrstva NikeOne; v tejto ceste ju používajú len testy `tests_prematch.py` ako referenciu
parsovania – produkčný zber ide cez `cdp_source.py`). Špecifické pre Niké ostáva: mapovanie natívnych
kódov tipov a výber koreňového slugu športu z `menu` parametra URL.

## Mapovanie na kontrakt

Zápas = natívny `sportEventId`; trh = natívny `betId` (dvojtip navyše ako `<betId>/double`);
výber = natívny `tip` (pri opakovanom kóde `tip/poradie`). Šport = koreňový slug z `menu` parametra
zoznamovej URL (`/futbal` → `soccer`), pretože detail slug neobsahuje; neznámy slug = `sport=None`
a trh sa neporovnáva. Čas začiatku = `expiration` s časovým pásmom; chýbajúci čas alebo dvojica
účastníkov sa nedopĺňa odhadom. `confirmed_at = captured_at`, `max_age = 120 s`.

Plné CDP dáta zachovajú `statisticsId` ako zdrojovo lokálny `nike-statistics`;
konzistentný a menovite označený tracker dokladá kandidáta `nike-betradar`.
Ani jeden namespace nie je automaticky zdieľaný s inou stávkovkou. `betParticipants`
nemá doloženú väzbu ID na rolu, preto sú ID len v `extra.unassigned_participant_ids`.
Zhodné hlavičky zo zoznamu a detailu sa dopĺňajú bez predĺženia platnosti ceny.
Skutočný rozpor identity ostáva vetom; staršia odpoveď ho nezmaže. Zmena štartu alebo stavu s tou istou
doloženou natívnou identitou je dočasné veto. Obnoví ju až súčasný úplný detail; cena zo zoznamu
nepredĺži platnosť starého termínu. Natívne `isLive: true` uzavrie PREMATCH bez preklopenia do LIVE.

| Natívny kód (PREMATCH) | Význam | Dôkaz |
|---|---|---|
| `361` | 1X2 celý zápas + dvojtip | Herný plán §8.2.1–2, §15.1; kódy 49/88/50 a 52/51/53 |
| `223` | 1X2 1. polčas + dvojtip | tamtiež, period `half1` |
| `374` | 1X2 2. polčas + dvojtip | tamtiež, period `half2`; `markets[].name` = „2.polčas“ |
| `627` | Výhra bez remízy | §14 bod 10 (pri remíze kurz 1,00) |
| `657`, `658` | Výhra bez remízy 1. / 2. polčas | §14 bod 10; `markets[].name` „Bez remízy 1.pol.“/„2.pol.“ |
| `122` | Oba tímy skórujú | §15.1, explicitné áno/nie |
| `3675`, `507`, `508` | Počty gólov zápasu / 1. / 2. polčasu | §15.1, `betParams` + popisy výberov; `markets[].name` polčasu |
| `623`, `624` | Počty gólov domácich / hostí | `markets[].name` „Počet gólov dom.“/„hos.“ + `header` menuje ten tím |
| `4393`, `4396`, `4395`, `4397` | Počty gólov domácich / hostí v 1. / 2. polčase | `markets[].name` „1./2.polčas počet gólov prvý/druhý tím“ |
| `458` | Handicap na góly, čiara domácich | §14.3, opačné podpísané čiary účastníkov |
| `109` | Výsledok do rozhodnutia (nie 90 minút) | §14 bod 6; scanner tento význam neporovnáva |

Ostatné typy sa zbierajú s `semantics=None` a dôvodom v `note`. Celé línie sú povolené len v
doložených rodinách a výpočet rešpektuje push. Štvrtinové čiary ani neisté znamienko handicapu
sa neporovnávajú. **Promo box** (`boxes[].special`) nie je variant trhu – v zázname nesie
zoznam trhov zápasu; variant dokazuje až pole betu (`extras=['SUPER_CHANCE']` pri trhu `5659`).

**Riziko vyrovnania (nezmenené z vetvy).** Herný plán účinný od 1. 7. 2025, §13.3 bod 5: Niké vráti
TIP v kombinácii s istou výhrou, aj pri viacerých stávkach; vrátený TIP sa vyhodnotí podľa §13.2.
Klauzula neuvádza výnimku ani príklad pre kombináciu s inou stávkovkou. Bez písomného potvrdenia Niké
sa použiteľnosť na produkčnú arbitráž nepredpokladá – to je dôvod, prečo sú natívne pravidlá
v `mapping.py` doložené, ale prevádzkové riziko ostáva otvorené.

## Konfigurácia, spustenie, testy

Táto vetva je browser-dependent výnimka podľa `references/architecture.md`: zber stojí na Chrome
(Xvfb + CDP) a na `tools/bet365-cdp/main.mjs`. Bez nich adaptér nemá dáta.

Bez centrálnej konfigurácie sú `nike_rps`, `nike_technical_max_rps`, `nike_hard_max_rps`, `nike_initial_rps`
a `nike_adaptive_ceiling_rps` záložné hodnoty. `nike_rate_window_sec` určuje okno učenia, `nike_round_sec`
odstup kôl, `nike_hours` horizont a `nike_menus` záložné menu. Stav regulátora overiť na bežiacom zberači;
uložené maximum nie je aktuálne tempo ani dôvod prekročiť schválený rozpočet.

```bash
# server: brána pre prematch stránky (Niké je jedna z nich)
CDP_INGEST_TOKEN=… INGEST_REMOTE_TOKEN=… python -m surebet.cdp_gateway serve \
    --host 127.0.0.1 --port 8780 --state-dir /var/lib/surebet-server --sites nike
# automat (prematch profil, Xvfb :92, CDP 9223)
SUREBET_NAME=prematch node tools/bet365-cdp/main.mjs     # config.json: sites ["nike"], collect_all true
# scanner
BOOKMAKERS=nike INGEST_REMOTE=nike=http://127.0.0.1:8780 INGEST_REMOTE_TOKEN=… python -m surebet.main
# alebo bez INGEST_REMOTE (default CDP_GATEWAY_URL)
BOOKMAKERS=nike python -m surebet.main
```

`adapter.build()` → `wire.RemoteAdapter(INFO, config.INGEST_REMOTE.get("nike") or config.CDP_GATEWAY_URL,
config.INGEST_REMOTE_TOKEN)`. Testy:

```bash
node tools/bet365-cdp/test-nike.mjs                        # katalóg/rotácia/stránkovanie zberača (bez Chrome)
venv/bin/python -m surebet.bookmakers.nike.tests          # CDP cesta: záznamy, katalóg, prechod, plan, arbitráž
venv/bin/python -m surebet.bookmakers.nike.tests_prematch # referenčné parsovanie NikeOne (z vetvy)
venv/bin/python -m surebet.ingestion evidence nike
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py nike --inspector .
```

Runtime závislosti: Python 3.11 (`requests` pre `RemoteAdapter`), Node 22 + Chrome pre zberač. `cbor2`
sa nevyžaduje – LIVE push parser do tejto cesty nepatrí.

## Ladenie

- `python -m surebet.ingestion status` – pokrytie, použiteľnosť zdroja, dôvody vyradenia trhov.
- `python -m surebet.ingestion explain nike <fixture_id>` – prečo konkrétny trh (ne)ide do arbitráže.
- `GET /api/status` brány: `sites.nike.state`, `accepted`, `rejected{code}`, `source.age/fixtures/markets`
  a `package` (stav z `CaptureSource.status()`: `listed`, `detailed`, `last_error`, `menus_declared` vs
  `menus_listed`, `pages` per menu, `ends` = dôvody konca reťazcov, `swept` = menu, z ktorých sa smie mazať,
  `pending` = zápasy bez cien, `overdue` = zápasy s vypršanou cenou).
- Hlásenie karty (`__surebet_state`) nesie `rps` a `adaptive_rate` (tempo, strop, dôvod poslednej zmeny)
  vrátane počtu kandidátov s trhmi na obnovu (`useful_due`) a pokusov podľa skupín (`fair_attempts`,
  `first_attempts`, `useful_attempts`). Tempo sa smie dvihnúť iba pri tlaku na obnovu a zdravom okne;
  limit povoleného rozpočtu neprekročí ani po načítaní naučeného stavu.
- `adaptive_rate.queue_wait_ms` je čakanie na povolenie; `request_latency_ms` je čas do HTTP hlavičiek.
  Nezahŕňa načítanie tela, parsovanie ani príjem v Gateway. Počet úspešných detailových požiadaviek
  nie je počet rôznych zápasov s novým potvrdením.
- `python -m surebet.cdp_gateway sites list --state-dir …` ukáže, či stránka nie je vypnutá;
  po ručnom vypnutí ju vráti `sites enable nike --state-dir …`, odmietnutie prístupu (403/429/…)
  zmaže iba `sites resume nike --state-dir …` po vyriešení príčiny (bežiaca brána zmenu načíta do ~1 s).
- Odmietnutia v balíku: `unknown_url` (iná cesta než search/extended, napr. LIVE push alebo cudzia
  doména), `not_json`, `parse_error` (chýbajúci `captured_at`, iný event v detaile, bet mimo eventu,
  chýbajúce polia). `__surebet_blocked`/`__surebet_state` brána zachytí skôr, než sa dostanú sem.
- Typická porucha: `source.usable=false` + `state=silent` = automat neposiela; `plan.disabled` obsahuje
  `nike` = stránka je operátorom vypnutá alebo ju Niké odmietlo (403/429/401).

## Známe obmedzenia

- **LIVE sa nezbiera** (`INFO.live=False`) – CDP zberač číta len PREMATCH endpointy.
- `complete=True` vyžaduje dobre formovaný detail so zhodným natívnym `betCount`. Pri čiastočnom detaile
  sa význam použije len na trhoch, ktorých vlastné polia ho dokladajú.
- Šport sa určuje z `menu` parametra zoznamovej URL; detail bez predošlého zoznamu (napr. po reštarte
  brány) ostane so `sport=None`, kým nepríde zoznam.
- Úplnosť katalógu nie je dokázaná: `hasMoreBets: false` uzatvára jeden reťazec, nie celú ponuku
  bookmakeru. Historický HAR ukazuje aj koreňové a ligové stránky bez dátumu (`live=true`), ale
  neporovnáva ich súbežne s produkčnou cestou `live=false` s dátumom. `Coverage.complete=False`.
- Pri 1/s a odstupe 1,1 s sa do 120 s zmestí najviac približne 109 plných detailov, aj keby sa nerobil
  žiadny discovery. Zobrazenie aktuálnych cien zo zoznamu nie je potvrdením trhov, ktoré posiela iba
  detail. Pokrytie ponuky preto treba vyhodnocovať oddelene od pokrytia čerstvými cenami.
- Maže len úplný reťazec pre daný deň/menu; starší záznam mimo okna môže ostať v inventári,
  ale jeho nepotvrdené ceny expirujú cez `max_age`.
- Promo box (`boxes[].special`, v zázname `superchance`) je prezentácia, nie variant trhu: nesie celý
  zoznam trhov zápasu, takže jeho bežné trhy sa klasifikujú. Variant sa pozná podľa poľa betu
  (`extras=['SUPER_CHANCE']`) a taký trh ostáva bez sémantiky.
- Zberač neposiela hlavičky ani cookies; všetko sú verejné JSON telá. Sanitizácia: `capture_summary.py --strict`.

## Wave 1 (`feat/nike-v2-acquisition`, 5. 12. 2026 — offline, pred nasadením)

Základ: Wave 0 `5b377907e7624d69e6031f7f9f26220c5308bc7f`. Všetky zmeny ostávajú izolované na vetve
`feat/nike-v2-acquisition` v `/tmp/surebet-ws-nike`; produkcia na `proxmox2` sa v tejto vlne nemenila.

- **Paralelný worker pool (`tools/bet365-cdp/nike.mjs`):** `priorityDetails()` využíva spoločný
  `createWorkerPool` z Wave 0 (`pool.mjs`) s Little's Law dimenzovaním (`detailWorkers()` v rozsahu `1..8`
  podľa `ewmaRtt × rate`). Všetky workery zdieľajú jeden `AdaptiveRate.pace()` v `get()`, takže súbežnosť
  nikdy neprekročí rozpočet, nepredbehne backoff ani neodošle duplicitný in-flight detail. Technický strop
  zberača pre `nike` je `20 req/s` (operátorom deklarovaný strop v `source_budgets.json`, nie predvolená
  štartovacia hodnota; podtriedy `doxx`/`fortuna` ostávajú na `10 req/s`).
- **Optimalizácia zoznamov (`boxes/search/portal`):** predvolený režim `nike_list_mode: 'optimized'` používa
  bez-dátumové dopyty (`date=`, upload `&scope=all`) a dynamické zoskupovanie jednostránkových športov do
  multi-`menu=` skupín po 6 (`MULTI_MENU_GROUP_SIZE=6`). Pri `cap` alebo chybe sa kategória automaticky
  prepne na `date=` fallback (`DATE_FALLBACK_TTL_SEC=1800 s`) a každý 10. prechod je autoritatívny dátumový
  (`AUTHORITATIVE_DATE_EVERY=10`). `cdp_source.py` vyhodnocuje `_settle()` fail-closed pre dátumové aj
  bez-dátumové reťazce a koreňový slug rieši z `sportId` katalógu.
- **Úspora 1-trhových detailov a oddelenie neúplných detailov:** `cdp_source._single_market_list_ok()` označí
  zápas ako `single_ok=True` len pri `declared_markets == 1`, úplnom overenom detaile, čerstvom potvrdení zo
  zoznamu a periodickej kontrole každých 900 s. Opakovane neúplné detaily (`incomplete_count > 0`) idú do
  vlastnej linky s exponenciálnym backoffom (`60..600 s`) a nevyžierajú rezervu linky `first` pre nové zápasy.
  `plan.detail` ostáva spätne kompatibilný: `[id, target, prior, start, due_keys, detail_at, incomplete_count, single_ok]`.
- **Horizontové plánovanie, overlap a cielené overenie:** `nextPriority()` používa `age / goal(horizon)`
  (`HORIZON_GOALS`: `<1h 30s`, `1–6h 60s`, `6–24h 120s`, `>24h 180s`, pozadie `240s`), konzumuje
  `plan.overlap` cez `overlap.mjs` (`overlapSnapshot`/`priorityScore`), reportuje `missedDeadlines` a ponúka
  `verifyFixture(item)` + `attachVerifyPoller(api)` pre C4 cielené obnovenie cez spoločné pacing.
- **Jednotná politika čerstvosti (TTL):** `mapping.effective_max_age(policy)` a `cdp_source._ttl()` delegujú
  na `surebet.ingestion.freshness.PrematchFreshnessPolicy` (`120 s` v režime `legacy`, `300 s` v `unified_300s`).
  `nike.mjs` rešpektuje rovnakú politiku cez `candidateTtlSec` (`nike_candidate_ttl_sec` / `freshness_mode`).
- **Defenzívna validácia trhov:** `mapping.py` číta `validationRules.minMultiple` do `Market.extra["min_multiple"]`
  (bridge odmietne `> 1` ako `combo_only`), zamknuté bunky s `odds > 1` sú vždy `offered=False`, pri čiastočne
  zamknutých bunkách 1X2/DC sa príslušná strana suspenduje (`dc_recalc_locked=True`), a pri rozpore 1X2↔DC s
  časovým posunom `> 30 s` (`tol = 0,04`) sa staršia polovica suspenduje (`dc_1x2_contradiction=True`).
- **SRL výnimka, e-športy, review a deep-linky:** `is_srl_event()` odfiltruje SRL zápasy pred plánovaním
  (v 1 049 produkčných zápasoch z 1. 12. 2026 bolo nájdených 0 SRL); 8 e-športových slugov sa zachováva pod
  `sport="esports"` a `extra["esport_game"]`. `status()["market_review"]` vracia agregované neklasifikované
  typy (`market_review_evidence()`). `NikeAdapter.deep_link_capabilities()` vracia `NIKE_DEEP_LINK_CAPABILITIES`
  (`event_url=True` len pri validnej URL v povolenej doméne `www.nike.sk`/`nike.sk`, nikdy generický root;
  `market_url=False`, `selection_url=False`, `prefill_betslip=False`).
- **Požiadavky na zmeny pre Shared Core (mimo vlastníctva Wave 1):**
  1. **CR-1 (`tools/bet365-cdp/main.mjs:360`):** v `nikeLoop()` odovzdať `api` helper do `nike.attachVerifyPoller(api)`,
     aby sa C4 cielené obnovenie (`createVerifyPoller`) spúšťalo automaticky v produkčnej slučke.
  2. **CR-2 (`tools/bet365-cdp/blocked.mjs`):** `reportBlocked()` v súčasnosti konvertuje `status` na reťazec,
     kým existujúce testy (`test-flush.mjs:197`, `test-nike.mjs:261`) očakávajú numerický `status`. Zjednotiť
     typ pred centrálnym napojením `reportBlocked()`.
  3. **CR-3 (spoločný proxy transport):** `nike.mjs` beží cez CDP kartu prehliadača; prípadná per-bookmaker
     proxy konfigurácia musí byť riešená na úrovni spúšťania Chrome profilu (Shared Core / systemd).

## Podmienka aktivácie po `d92c231`

Centrálny strop Niké je 20 HTTP/s; posledná uložená dvojica tempo/strop bola 9,45/9,45. Nie je to namerané tempo pri zastavenom automate. Paralelné detaily a stránka musia čerpať z toho istého regulátora vrátane chýb, pozadia a podradených kontextov. Samotné priznania `Fetch` na karte nedokazujú úplnosť. Staré naučené hodnoty neprepisovať. Kontrola všetkých zdrojov: [prevádzkový postup](../../../docs/remote-server-deployment.md#overenie-zberu-po-d92c231).
