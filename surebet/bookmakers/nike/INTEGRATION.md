# NikeSK – integrácia

Adaptér: `surebet/bookmakers/nike/` · identita kurzov `NikeSK` (rodina `Nike`) · web https://www.nike.sk/
Stav: overené na záznamoch a cez lokálnu bránu; reálny beh na serveri NEOVERENÝ · posledné overenie 24. 11. 2026
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md` (súhrnný stav ich nenahrádza).

Táto vetva (`feat/remote-server-deployment`) prevádzkuje Niké **cez existujúci CDP zberač**
(`tools/bet365-cdp/nike.mjs` → `surebet/cdp_gateway`), nie cez vlastný natívny adaptér. Mapovanie
a parsovanie pochádzajú z vetvy `feat/nike-ingestion` (commitnuté súbory, `mapping.py`, `prematch.py`),
ktorá ostáva referenciou pre neskorší návrat k natívnemu zberu.

## Čo adaptér zbiera

Anonymná PREMATCH ponuka NikéOne JSON API: športy, súťaže, zápasy, stávky a výbery vrátane
zamknutých, promo a neklasifikovaných trhov. Zberá sa **každý** trh a výber z odpovede; sémantiku
dostávajú iba futbalové trhy s dôkazom pravidiel v `mapping.py` (`RULES`). Neznámy šport alebo
pravidlo nie je dôvod na vyradenie z kontraktu – trh ostáva s `semantics=None` a `note`.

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
esport hier). Ligy z katalógu sa ako menu neotvárajú – koreňové menu vracia celý šport.

Menu sa **otáčajú v oknách** (`ceil(rate)` menu za kolo, teda 5 pri `nike_rps=5`, 1 pri nasadenom
`nike_rps=1`), aby katalóg nenaťahoval kolo: pri 32 menu sa celý katalóg obíde za 7 kôl (~70 s pri
`nike_rps=5` a `nike_round_sec=10`; pri 1/s je kolo dané dávkou 60 detailov ≈ 66 s, takže prechod
trvá ~25 min). Ceny nevisia na zozname – tie obnovuje plán detailov – takže pomalší obeh katalógu
oneskorí len objavenie nových zápasov.

Reťazec = deň × menu (`days(now, hours)`, predvolene 32 h dopredu). Stránkuje sa
`GET /api-gw/nikeone/v1/boxes/search/portal?...&order=<maxBoxOrder>&limit=100`, kým nenastane jeden
z koncov: `hasMoreBets != true` (`done`), chýbajúci kurzor (`no-cursor`), zopakovaný kurzor (`repeat`)
alebo strop 40 strán (`cap`). Žiadne trhové filtre: `collect_all: true` posiela surové telo, takže
`cdp_source.py` vidí všetky trhy a výbery.

Každá strana zoznamu nesie v URL diagnostické značky pre bránu (do požiadavky na Niké nejdú):
`pass` (jeden prechod katalógom), `page` (poradie strany v reťazci), `chains` (koľko reťazcov prechod má)
a na poslednej strane reťazca `end` (dôvod konca). Plán servera (`/api/ingest-wanted`) dodáva `wanted` =
ID zápasov, ktorým treba obnoviť detail; zberač ich radi podľa poradia v pláne (najbližšie k surebetu prvé)
a stiahne `GET /api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=<id>`.

Package `cdp_source.py` z toho skladá tri druhy vstupov:

- **katalóg** (`init-data/portal`) = deklarácia ponuky: koreňové menu so `sportId`. Nemerí sa z nej
  úplnosť, ale čo posledný prechod zozbieral – `status()["menus_declared"]` vs `menus_listed`,
  `pages` (strany per menu) a `ends` (dôvody konca reťazcov).
- **zoznam** (`boxes/search/portal`) = objav: zápas + jeho bety z tej istej stránky. Zápas sa publikuje
  ako `complete=False` (bez sémantiky) – stránka nie je úplný detail. Zápas z menu, ktoré sa v `mapping.py`
  nepozná (napr. nová esport hra), sa **zbiera** s `sport=None` a trhmi bez sémantiky.
- **detail** (`boxes/extended/sport-event-id`) = ceny: `complete=True` práve vtedy, keď sa počet stávok
  zhoduje s natívnym `betCount` a event nie je `isLive`.

**Odstraňovanie (fail closed).** Prechod katalógom je úplný len vtedy, keď prišiel počet reťazcov, aký
strana deklaruje (`chains`), každý reťazec skončil na `done` a prišli jeho strany `0…posledná` bez diery
(stratená strana inak vyzerala ako prejdené menu). Iba z menu úplného prechodu sa maže zápas,
ktorý v ňom nebol a ktorého posledný capture je starší než štart prechodu (a ktorý nemá čerstvý detail –
ten dokazuje, že zápas existuje). Neúplný prechod (chýbajúci `end`, `error`, `cap`, `repeat`, iný počet
reťazcov) nemení nič; menu mimo okna rotácie sa tiež nemazže. Starší zberač bez značiek sa správa ako predtým
– nič sa nemaže.

Detail má prednosť pred zoznamom. `plan()` vracia `{"wanted": [...]}`: všetky známe zápasy bez detailu
alebo so detailom starším než `PRE_MAX_AGE`, zoradené podľa začiatku (najskôr začínajúce prvé) –
presne tvar, ktorý `nike.mjs` číta (`wanted()[this.site]`, poradie = priorita detailu). Začaté zápasy
sa neplánujú: `ingestion.bridge._fixture_reason` ich odmietne ako `started`, takže ich detail by bol
premárnená požiadavka (v katalógu ostávajú pre pokrytie; rovnaké pravidlo ako `doxxbet`). Štart pre
plán berie `_planned_start()` z **novšieho** záznamu (zoznam môže štart posunúť); inak by zápas, ktorý
podľa starého detailu už začal, nedostal detail, ktorý by štart opravil. Ceny ani exportovaný štart sa
pritom nemenia.

## Transport a protokoly

`GET` na `https://www.nike.sk/api-gw/nikeone/v1/...` vykonáva otvorená karta v Chrome for Testing
(CDP `Runtime.evaluate` s `fetch` v kontexte stránky), nie samostatný HTTP klient. Zberač posiela
položky `{"url", "body": null, "data", "captured_at"}` na `POST /api/ingest` brány, gzip, hlavička
`X-Ingest-Token`. `collect_all: true` znamená **bez orezania** (`trimNike` sa nepoužije) – do brány ide
surové telo API, takže `cdp_source.py` vidí všetky trhy, nie len `KEEP` zoznam z `nike.mjs`.

Rýchlosť: `nike_rps` (predvolene 5/s, strop 10/s), pri 403/429 zberač na 30 minút zastaví a zníži strop
na 75 %; hlásenie `__surebet_blocked` ide do brány ako stav stránky (`denied`/`rate_limited`), nie do
balíka. Bez prihlásenia, bez cookies v repozitári.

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
Preukázaný rozpor zostáva vetom do konca životnosti natívneho záznamu v zdroji;
oneskorená odpoveď ho nezmaže. Kurzy a neklasifikované trhy ostávajú zachované.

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

Ostatné typy (presný výsledok, prvý gól, kombinácie, individuálne štatistiky, promo varianty, iné
športy) sa zbierajú s `semantics=None` a dôvodom v `note`. Podporované sú **polové aj celé** čiary
(celú počíta arbitráž len v páre čiar, lebo môže vrátiť vklad); štvrtinové čiary a neisté znamienko
handicapu sa neporovnávajú. **Promo box** (`boxes[].special`) nie je variant trhu – v zázname nesie celý
zoznam trhov zápasu; variant dokazuje až pole betu (`extras=['SUPER_CHANCE']` pri trhu `5659`).

**Riziko vyrovnania (nezmenené z vetvy).** Herný plán účinný od 1. 7. 2025, §13.3 bod 5: Niké vráti
TIP v kombinácii s istou výhrou, aj pri viacerých stávkach; vrátený TIP sa vyhodnotí podľa §13.2.
Klauzula neuvádza výnimku ani príklad pre kombináciu s inou stávkovkou. Bez písomného potvrdenia Niké
sa použiteľnosť na produkčnú arbitráž nepredpokladá – to je dôvod, prečo sú natívne pravidlá
v `mapping.py` doložené, ale prevádzkové riziko ostáva otvorené.

## Konfigurácia, spustenie, testy

Táto vetva je browser-dependent výnimka podľa `references/architecture.md`: zber stojí na Chrome
(Xvfb + CDP) a na `tools/bet365-cdp/main.mjs`. Bez nich adaptér nemá dáta.

Kľúče v `config.json` zberača: `nike_rps` (strop požiadaviek, default 5/s, max 10), `nike_round_sec`
(dĺžka kola), `nike_hours` (ako ďaleko do ponuky sa chodí, 6–168 h) a `nike_menus` – záložný zoznam menu
v tvare čistých slugov (`["/futbal", "/hokej"]`); použije sa len vtedy, keď katalóg stránky nepríde.
Okno rotácie sa nekonfiguruje: je `ceil(rps)` menu za kolo.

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
  `menus_listed`, `pages` per menu, `ends` = dôvody konca reťazcov, `swept` = menu, z ktorých sa smie mazať).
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
- `complete=True` je len vtedy, keď sa detail zhoduje s natívnym `betCount`; inak je zápas `complete=False`
  a jeho trhy nedostanú sémantiku (fail closed).
- Šport sa určuje z `menu` parametra zoznamovej URL; detail bez predošlého zoznamu (napr. po reštarte
  brány) ostane so `sport=None`, kým nepríde zoznam.
- Úplnosť katalógu nie je dokázaná: menu sa berú z `init-data/portal` (32 koreňových menu v zázname),
  ale `hasMoreBets` na poslednej strane nie je dôkazom, že v tom menu nič nechýba, a ligy sa ako menu
  neotvárajú. `Coverage.complete=False`, `Coverage.gaps` vypisuje menu, ktoré v prechode chýbali.
- **Menu sa otáčajú:** jedno kolo obíde `ceil(rate)` menu (5 pri `nike_rps=5`, ale nasadené
  `nike_rps=1`, takže 1 menu za kolo). Nový zápas sa preto objaví neskôr; ceny to neovplyvňuje (tie
  riadi plán detailov, `PRE_MAX_AGE = 120 s`). Nasadené tempo 1/s: kolo = dávka detailov (60 požiadaviek
  po 1,1 s) ≈ 66 s, prechod katalógom (31 menu × 2 dni = 62 reťazcov) ≈ 25 min; detailný obeh
  (1018 zápasov) ≈ 19 min, takže čerstvých (≤ 120 s) je súčasne len `rate × max_age` ≈ 109 zápasov
  (simulácia: 1182 s medián obnovy, 10,3 % zápasov v okne).
- Odstraňovanie je obmedzené na menu úplného prechodu: zápas v menu, ktoré práve nebolo v okne rotácie
  alebo ktorého reťazec nedobehol, sa drží (a vyprší cez `max_age`), kým ho neprejde úplný prechod.
- Promo box (`boxes[].special`, v zázname `superchance`) je prezentácia, nie variant trhu: nesie celý
  zoznam trhov zápasu, takže jeho bežné trhy sa klasifikujú. Variant sa pozná podľa poľa betu
  (`extras=['SUPER_CHANCE']`) a taký trh ostáva bez sémantiky.
- Záznam obsahuje **len futbal** (4 zápasy, `sportId=1`); trhy ostatných športov nemajú dôkaz významu, takže
  sa zbierajú bez sémantiky. Nejde o obmedzenie zberu – chýba záznam detailu z tých menu.
- Zberač neposiela hlavičky ani cookies; všetko sú verejné JSON telá. Sanitizácia: `capture_summary.py --strict`.
- Reálny beh na serveri (Xvfb + Chrome + brána + scanner) NEOVERENÝ – táto vetva ho neabsolvovala.
