# bet365-cdp – automat a CDP zberače

Node program, ktorý ovláda vlastné karty v Chrome s ladiacim portom (Bet365, Niké, DOXXbet, Tipsport,
Tipos/Synottip, Stake). Každú požiadavku vykoná OTVORENÁ STRÁNKA stávkovky (fetch v jej kontexte), plánuje ich
tento program. Zásady: len čítanie ponuky, žiadne prihlásenie, tempo so stropom, pri blokácii okamžitá pauza.

- `main.mjs` – spustenie, plán zo servera, odosielanie (`/api/ingest`), heartbeat; `core.mjs`/`cdp.mjs` – Bet365 karty,
- `nike.mjs` (+ `doxx.mjs`, `fortuna.mjs`), `tipsport.mjs`, `tipos.mjs` (Tipos aj Synottip), `stake.mjs` – zberače; Tipsport prijíma iba vlastné ceny, bez pomocného kanála.
  Pomocný kanál Chance sa nezbiera (produkčné 403 odmietnutie): záznam v `MARKER_HOSTS` a atribút `via` ostávajú
  len pre čitateľnosť historického zákazu – žiadny kolektor ani náhradná cesta sa nespúšťa,
- `plan.mjs` – spoločné pravidlá plánu (`plan.disabled`), čerstvosť plánu, miestny zákaz, doručenie hlásenia
  a rozpoznanie overovacej stránky,
- `queue.mjs` – fronta odosielania (413 = príliš veľká dávka sa rozdelí), `test-*.mjs` – offline testy (`node test-flush.mjs`,
  `node test-plan.mjs`).

## Sieťový rozpočet kariet (browser-budget.mjs)

Zdroje s rozpočtom (Niké, DOXXbet, Fortuna, Tipsport, Tipos, Synottip, Stake) majú sieťový permit cez CDP
`Fetch.requestPaused`: JEDEN `AdaptiveRate` kolektora admittuje **všetky** požiadavky karty od prvej navigácie –
navigáciu, podzdroje, natívne časovače stránky (pozadie) aj API volania kolektora. Pozadie preto nemôže obísť
rozpočet zdroja a druhý regulátor sa nepridáva. Kolektor pri `networkPaced` sám nepace-uje (žiadne dvojité
čakanie); učenie výsledkov (`observe`) ostáva v ňom len pre vlastné požiadavky. Fail-closed pravidlá:

- kolektor musí implementáciu potvrdiť (`this.networkPaced = true`), inak sa karta vôbec neotvorí – bez
  potvrdenia by tempo čakalo dvakrát alebo by pozadie bežalo nechránené,
- chyba permitu, chýbajúci regulátor alebo koniec epizódy = požiadavka zlyhá (Aborted), nikdy sa nepustí,
- na konci epizódy a pri ukončení programu sa karty zdrojov s rozpočtom zatvárajú – zatvorená stránka neposiela
  nič, preto nikdy nebeží pozadie bez interceptu (ani počas 5 s medzier medzi epizódami),
- oddelené meranie vlastných požiadaviek a pozadia (`actual_rps`/`background_rps`) je len telemetria v okne
  a v `status.json` (`budgets.<site>`) – rozpočet sa ním neriadi, pacing už pozadie admittuje priamo.

Bet365 nie je v tomto režime: nemá per-source rozpočet (`source_budgets.json` = reference_only) a jeho karty
riadia `minGap` plánovače; zákaz mu vynucuje plán brány a miestny zákaz ako doteraz. WebSocket rámce CDP Fetch
nezachytáva – kryté sú požiadavky, ktoré vieme riadiť; otvorenie WS spojenia permitom prejde.

## Premenné prostredia

| Premenná | Význam |
|---|---|
| `SUREBET_SERVER` | adresa servera (brány alebo starého panela), napr. `http://127.0.0.1:8780` |
| `SUREBET_TOKEN` | token zberača, posiela sa v `X-Ingest-Token` |
| `SUREBET_NAME` | meno automatu → hlavička `X-Surebet-Automat` na každej požiadavke (brána podľa neho vidí `automats`) |
| `SUREBET_CDP_PORT` | port ladiacich protokolov Chrome (predvolene 9222) |
| `SUREBET_SITES` | zoznam stránok, ak nie je v `config.json` |
| `SUREBET_DATA_DIR` | priečinok pre VŠETKY zapisované súbory (`automat.log`, `visits.log`, `pause.txt`, `stop.txt`, `status.json`, `denied.json`, `bet365-blocked.json`, `standalone.json`, `state.json`, `<site>-state.json`, `chance-state.json`, `tipos-wanted.json`, `dumps/`, `shots/`, `record/`); predvolene priečinok programu |
| `SUREBET_CONFIG` | cesta k `config.json` (predvolene `config.json` pri programe) |
| `SUREBET_STATE` | cesta k `state.json` (má prednosť pred `SUREBET_DATA_DIR`) |
| `SUREBET_RELAUNCH=1` | spúšťací súbor na Windows smie po páde Chrome spustiť nové okno (kód 76) |
| `SUREBET_REQUIRE_PLAN=1` | server je brána: bez čerstvého plánu (max. 30 s, so zoznamom `disabled`) sa **nič nezbiera**. Na serveri povinné (`ExecStartPre` jednotky to overí); bez neho sa režim brány pozná až podľa prvého plánu s `disabled` |
| `SUREBET_BET365_RECEIVER` | adresa receivera rozšírenia (`http://127.0.0.1:8771`): blokácie z jeho `/status` automat prevezme ako miestny zákaz. Prázdne = nepoužíva sa |

## config.json (okrem pôvodných kľúčov)

`server`, `token`, `port`, `sites`, `min_gap_sec`, `tabs`, `gc_every`, `recycle_min`, `alt_ah`, `standalone`,
`detail_hours`, `skip`, `server_targets`, `sports`, `expand`, `record_sec`, `record_minutes`, `synottip` (bool),
a tempo/prekrytie jednotlivých zberačov: `nike_rps`, `nike_round_sec`, `nike_hours`, `doxx_rps`, `doxx_round_sec`,
`doxx_hours`, `fortuna_rps`, `fortuna_round_sec`, `fortuna_hours`, `tipsport_rps`, `tipsport_list_sec`,
`tipsport_sports`, `chance_rps`, `chance_from`, `chance_goal_sec`, `tipos_*`/`synottip_*`
(`_rps`, `_list_sec`, `_hours`, `_sports`, `_full`, `_details`), `synottip_page_size`
(predvolene 100), `synottip_max_pages` (20; Synottip berie športy z katalógu stránky a žiada všetky ponúkané typy
trhov – `surebet/bookmakers/synottip/INTEGRATION.md`), `tipsport_bulk_views` (výslovný zoznam experimentálnych `matchView`; predvolene vypnuté),
`tipsport_bulk_sec` (120), `nike_menus` (záložný zoznam menu, keď `init-data/portal` zlyhá).

Pre polling platia samostatné nastavenia `<zdroj>_initial_rps`, `<zdroj>_adaptive_ceiling_rps`,
`<zdroj>_hard_max_rps`, `<zdroj>_rate_window_sec`; bez nového schváleného stropu sa tempo nezvýši nad
pôvodné `<zdroj>_rps`. Pre Niké je `nike_technical_max_rps=10` technický limit transportu, nie
povolenie zvýšiť `nike_hard_max_rps=1`. [Prevádzková politika a metriky](../../docs/adaptive-bookmaker-rates.md).

Režim brány (plán s `disabled`): Synottip stránkuje zoznam športu (`Top`/`Skip`, koniec kratšou stránkou alebo
`UnpaginatedEventCount`), Stake zbiera plné kurzy všetkých turnajov v ohraničenej rotácii (plán = priorita) so
stránkovaním `fixtureList`, Niké objavuje menu z `init-data/portal` (rotácia `ceil(rate)` menu za kolo,
`limit=100`, strop 40 strán), Tipsport voliteľne číta bulk pohľady `POST /rest/offer/v3/offer` (jeden pohľad pre
všetky športy). Starý panel dostáva presne pôvodné požiadavky.

SYNOTtip: pri presmerovaní úvodného dokumentu čítaj v `Synottip: main_document` polia `relation`
a `target_kind`. Kategória opisuje tvar cieľa, nie príčinu presmerovania. `live_route` ani `event_route`
neobsahujú identifikátor; `other` znamená neznámu cestu, `external` iný pôvod. Pri chýbajúcom, neplatnom
alebo viacnásobnom `Location` rozhoduje iba `relation`. Každé 3xx zastaví zber pred inicializáciou API.

Nové:

- `collect_all: true` (predvolene `false`) – zberače posielajú SUROVÉ odpovede API (tabuľka nižšie). Tempo,
  zoznamy športov a plán ostávajú rovnaké. Detaily DOXXbetu a Niké sa bez surovej odpovede odmietnu
  (`parse_error`), preto je `collect_all` pre CDP cestu potrebný.

## `collect_all` – kto čo posiela surovo

| Zberač | Bez `collect_all` | S `collect_all: true` |
|---|---|---|
| Niké | `trimNike` | celé telo odpovede |
| DOXXbet | `trimDoxx` | celé telo (detail sa inak odmieta) |
| Tipsport | `trimList`, `trimDetail` | celé telo zoznamu aj detailu |
| Chance | `trimDetail` | celé telo detailu |
| Stake | len trhy zo `KEEP` | všetky trhy z požadovaných skupín |
| Tipos/Synottip | nič (surový protobuf) | nič (surový protobuf) |

## Plán zo servera

`GET /api/ingest-wanted?source=cdp` vracia `{"at": sekundy, "disabled": ["nike"], "wanted": {...}, "hot": {...}}`.
Zberače čítajú:

| Zberač | kľúč | tvar |
|---|---|---|
| Niké / DOXXbet | `wanted.nike`, `hot.nike` / `wanted.doxxbet`, `hot.doxxbet` | zoznam čísel zápasov |
| Tipsport, Chance | `wanted.tipsport`, `hot.tipsport` | zoznam čísel zápasov |
| Tipos, Synottip | `wanted.tipos` / `wanted.synottip` (+ `hot`) | zoznam čísel zápasov |
| Stake | `overlap.stake`, `boost.stake` | natívne ID zápasov zo zdieľaného C3/C4 |

Stake používa plné stránky turnajov pre pozadie a `slugFixture(fixture:)` pre konkrétny zápas.
Každý turnaj sa načítava samostatne. Zlučovanie turnajov cez GraphQL aliasy nie je aktívne.
`generation.stake` viaže odovzdané ceny na aktuálne povolenie brány. Deklarovaný počet zápasov,
neprerušené stránkovanie a vek vlastného potvrdenia trhu sú rôzne dôkazy.
V logu Stake sú dokončené prechody turnajov oddelené od individuálnych detailov.
HTTP odpoveď preruší sériu výpadkov karty, ale `errors` aj bez `data` patria do `gql_errors`.
Chýbajúce `data`, turnaj alebo `fixtureList` pri prechode zvyšujú `invalid`, nie `ok`.
Taká stránka sa neodošle a nepotvrdzuje odstránenie; platné `fixtureList: []` sa odošle.

Pri futbale a basketbale môže brána použiť `SportFixture.extId` v tvare `sr:match:<id>` od
`betradar` ako dôkaz identity. UUID ani slug nie sú spoločné ID. Worker odovzdá aj druhú
hlavičku s rozporným stavom alebo druhom. Brána pri kolízii dvoch UUID odoberie obom kladný
odkaz a cez `identity_extra_refs` zachová dôkaz proti spárovaniu. Oneskorený rozporný LIVE
riadok môže spárovanie zakázať, ale nepridá cenu. Worker a bránu treba aktualizovať spoločne.
Konfigurácia, limity, vypnutie a podmienky vydania: [integrácia Stake](../../surebet/bookmakers/stake/INTEGRATION.md).

`hot` sa použije len keď je plán čerstvý (`at` do 60 s). `disabled` (napr. `["nike","stake"]`) = stránka je
zakázaná (403/429/prihlásenie/overenie alebo operátor): zberač ju nechá tak, neposiela ani jednu požiadavku
a sám sa vráti, keď ju server vyberie zo zoznamu.

### Brána a miestny zákaz

- `SUREBET_REQUIRE_PLAN=1` (na serveri v `automat-*.env` povinné) alebo prvý plán s poľom `disabled` prepne automat
  do režimu brány. V ňom platí: plán starší ako 30 s alebo chýbajúci = **zakázané všetko** (zberače čakajú, Bet365
  nič neotvára); platný plán = rozhoduje jeho `disabled`. Automat sám dopytuje plán každú sekundu, takže po
  obnovení stránky pokračuje bez reštartu. Starý panel (`/api/ingest-wanted` bez `disabled`) sa správa ako doteraz.
- Zakázanú stránku Bet365 automat skontroluje pred každou návštevou aj počas nej (`d.denied`): rozbehnutá
  návšteva sa ukončí ako `blocked` a nič ďalšie sa neklikne. Zastavenie kvôli plánu **nie je** blokácia stránky –
  po povolení sa pokračuje bez zásahu človeka.
- Odmietnutie, ktoré automat sám videl (403/429/prihlásenie/overenie/HTML namiesto JSON), si zapíše do
  `<DATA>/denied.json` a stránku nezbiera ani po reštarte. Zákaz zruší až brána: keď ju uvedie v `disabled`
  (prevzala hlásenie), alebo keď po prevzatí hlásenia stránku už nepovoľuje = operátor spravil
  `surebetctl resume <stránka>`.
- `SUREBET_BET365_RECEIVER` (receiver rozšírenia): blokáciu, ktorú vidí rozšírenie (`/status`, ukončená karta so
  stavom `blocked`), automat prevezme ako miestny zákaz a nahlási bráne stavom `"challenge"` (receiver neuvádza
  HTTP kód). Už nahlásené karty si pamätá v `<DATA>/bet365-blocked.json`, takže reštart ich neposiela znova.
  Nedostupný receiver znamená len „žiadna informácia“ – zber pokračuje.

## Odosielanie (rovnaké pravidlá pre všetky zberače)

- dávka ide na `POST /api/ingest` gzipom, najviac 30 položiek na požiadavku;
- `413` = dávka je pre server príliš veľká (napr. po výpadku sa v nej zíde viac snímok): rozdelí sa na polovice
  a skúša znova; zahodí sa len tá jedna položka, ktorá je príliš veľká aj sama (nikdy sa neposiela tá istá dávka
  znova), `upload_error` v `status.json` a počet chýb rastie;
- iné chyby servera sa skúšajú znova (v rade najviac 300 položiek);
- `401`/`403`/`407`/`429` → 30 min pauza, strop na 75 % a hlásenie `<origin>/__surebet_blocked` s `{status, until}`;
  výnimka SynotTip `401`: ojedinelá sa preskočí, tretia po sebe obnoví reláciu novým načítaním stránky (najviac 6/h, `tipos.mjs` `on401()`);
- hlásenie blokácie ide **samostatnou položkou** s potvrdením z odpovede brány (`accepted`/`rejected`): vo fronte
  s kurzami sa jeho prijatie nedozvie (a brána by o zákaze nemusela vedieť). Neúspech sa opakuje (1→2→...→30 s), natrvalé
  odmietnutie (`bad_url` a pod.) sa ohlási a zahodí; `site_disabled` znamená, že zákaz už platí. Starý panel
  hlásenie dostane po starom (bez potvrdenia), aby sa jeho správanie nezmenilo;
- pri ukončení (`SIGINT`/`SIGTERM`, `stop.txt`, samoobnova) automat prestane otvárať stránky a ešte 20 s sa snaží
  doručiť čakajúce hlásenie – inak by ho reštart stratil; tých 20 s je tvrdý limit, ktorý plán zo servera ani nové
  hlásenie nepredĺži (inak by proces čakal, kým ho systemd nezabije);
- odpoveď, ktorá mala byť JSON, ale je HTML (typicky overovacia/prihlasovacia stránka) → hlásenie
  `__surebet_blocked` so stavom `"challenge"` (najviac raz za 5 min); nič sa neobchádza;
- položky z Chance nesú `"via": "chance"` (brána podľa toho vie, že stojí len pomocný kanál, nie celý Tipsport);
  starému panelu (plán bez `disabled`) sa hlásenie o blokácii Chance neposiela, aby nezastavilo Tipsport.

## PREMATCH: prehliadač a meranie prenosu

`main.mjs` sa pripája cez CDP. Binárku vyberá `deploy/bin/surebet-browser prematch`
z `browser-prematch.env`. Predvolené `PREMATCH_BROWSER=chromium` používa plné Chromium
(`BROWSER_BIN` alebo systémová binárka) na Xvfb s profilom `controlled`. Bet365, LIVE,
Phase B a ručné VNC zostávajú na plnom prehliadači.

- **Voliteľný pilot po zlúčení, iba centrálny operátor:** overiť guard, schválené zdroje, zálohu
  a návrat na pôvodné revízie. Skontrolovať efektívne `ExecStart` pre `browser@prematch`
  aj `automat@prematch`: drop-iny v snímke nasadenia pripínajú samostatné vydania.
  S vypnutým VNC nastaviť len `PREMATCH_BROWSER=chromium-headless-shell`.
  Predvolená cesta je `/usr/lib/chromium/chromium-headless-shell`; inú overenú binárku rovnakej
  verzie zadať absolútnou cestou `PREMATCH_HEADLESS_SHELL_BIN`. Shell má profil `controlled-shell`.
- Pozastaviť automat PREMATCH, reštartovať iba príslušný prehliadač, overiť výber v denníku,
  pripravenosť CDP a až potom obnoviť automat podľa schváleného plánu. Porovnať pri rovnakom
  zaťažení izoláciu kariet, rozpočty a odmietnutia, identitu a vek ponúk v Gateway, prenos,
  počet procesov, PSS a CPU. Pri STOP zachovať dôkazy a neobnovovať zber.
- **Návrat a ručné VNC:** pred otvorením VNC alebo pri odchýlke vrátiť `PREMATCH_BROWSER=chromium`
  a zopakovať riadenú výmenu. Pri štarte sa pri chýbajúcej binárke, neznámom režime,
  nedostupnom CDP porte alebo nepotvrdenom vypnutí VNC vyberie plné Chromium s hlásením
  `fallback`. Po spustení sa binárka automaticky nemení. Pri chybe štartu vrátiť aj
  pôvodné pripnuté vydania podľa zálohy. Sandbox a obmedzenia štartu platia v oboch režimoch.

`traffic.mjs` uzavrie HTTP požiadavku prvou koncovou udalosťou. Pri prerušení počíta prijaté
hlavičky a časť tela. Iba pri nekomprimovanom prenose môže dekódovaná veľkosť doplniť
oneskorenú sieťovú dĺžku. Pri kompresii je neúplná sieťová dĺžka dolná hranica.
Offline: `node test-traffic-abort.mjs`, `python3 ../../deploy/test_browser_launcher.py`;
pre každú binárku `CHROME_BIN=… node test-traffic.mjs` a `node smoke-transport-timing.mjs …`
(lokálny server, dočasné profily). Výsledok nedokazuje správanie poskytovateľa.

## E2E test (offline)

`venv/bin/python -m surebet.cdp_gateway.e2e --sites nike,doxxbet,synottip,tipsport,stake [--chance]` – postaví mock
HTTPS stávkoviek (Chrome má `--host-resolver-rules=MAP * 127.0.0.1:<mockport>`, takže každé meno ide na mock),
bránu, `main.mjs`, Inspector a krok scannera (`RemoteAdapter` → bridge → `find_surebets`); čaká, kým každá stránka
prijme položky a vyvezie zápasy s cenami, potom pošle 403 na jednu stránku a overí, že brána stránku staví
a zberač do nej prestane chodiť. Bez balíka `surebet/bookmakers/<site>/cdp_source.py` sa stránka preskočí.
`--chance` zapne aj druhý kanál Chance (vyžaduje Tipsport) a overí uploady s `via: "chance"`.
