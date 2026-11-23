# Tipos – integrácia

Adaptér: `surebet/bookmakers/tipos/` · identita kurzov `Tipos` (rodina `Tipos`) · web https://tipkurz.etipos.sk
Stav: overené na záznamoch a krátkym živým behom (`COVERAGE.md`), nie produkčne · posledné overenie 17. 11. 2026

## Čo adaptér zbiera

- **PRE-MATCH: všetky športy z katalógu, všetky zápasy a všetky trhy** (každý `Detail` = jeden trh,
  každý tip = výber). Katalóg ani typy trhov nie sú v kóde napevno – športy prichádzajú z
  `GetWebStandardCategories`, typy trhov z `AvailableGames` odpovedí (`adapter.py` `cycle()`/`_sport()`).
  Vynechané sú iba propagačné skratky katalógu s `IsVirtual=1` (duplikáty skutočných športov,
  `adapter.py` `cycle()`), syntetický filter `18446744073709551517 „Zápasy“` (server ho v `GameIds`
  odmietne HTTP 400, `api.available()`) a dlhodobé stávky bez súpera ostávajú zozbierané, ale bez `home/away`.
- **LIVE: všetky LIVE zápasy všetkých športov, len hlavné trhy** zo zoznamu `GetLiveEventsWL`
  (futbal/hokej/basketbal 1X2, góly/body, handicap; tenis víťaz, gemy, sety; … – 2–4 trhy na zápas, kým
  stránka uvádza 11–119). Fixture má `complete=False` a `declared_markets=DetailsCount`. Úplný LIVE detail
  posiela stránka len cez SignalR `livehub` (`subscribeToEventDetail`) – adaptér ho nepoužíva (pozri
  „Známe obmedzenia“).
- Šport pre scanner dostane len 7 natívnych športov (`mapping.SPORTS`: 28 futbal, 31 hokej, 2 tenis,
  5 basketbal, 41 volejbal, 43 stolný tenis, 54 hádzaná). Ostatné (napr. 42 šípky, 164 elektronický futbal,
  32 baseball) sa zbierajú s `sport=None` a bridge ich vyradí ako `sport_unmapped`.

## Objavovanie zápasov a trhov

Všetko sú `POST` JSON na `https://tipkurz.etipos.sk/WebServices…`; odpoveď `{Result, Token, Type, ReturnValue}`,
kde `ReturnValue` je base64 protobuf (PRE-MATCH) alebo JSON (LIVE). Schéma protobufu je zo skriptu stránky
`reactw/js/app.min.js` (v HAR) a podmnožina je v `api.py` `_SCHEMA`.

1. **Relácia:** `ApiSession/SportsBettingSessionService.svc/GetLiveInitData`
   `{"Version":"SK-I","LanguageID":17,"AppType":1|0,"CanGetRightBanner":false,"RecaptchaResponse":null}` →
   anonymný 32-znakový `Token` (`AppType` 1 PRE-MATCH, 0 LIVE). Žiadne cookies, žiadne prihlásenie.
   `Result 3` (SessionExpired) → nový token a jeden opakovaný pokus (`api.TiposClient.call`).
2. **Športy:** `Api/SportsBettingService.svc/GetWebStandardCategories` → strom šport → krajina → liga.
3. **Typy trhov športu:** `GetWebStandardEvents` s `Top 1` bez `GameIds` (raz za beh na šport) →
   `AvailableGames`. Hlavný typ športu (19 „Zápas“, 2 „Víťaz zápasu“, 13 basketbal…) v `AvailableGames`
   nie je – adaptér ho pridá z typov v zápasoch (`api.game_ids`). `GameIds` sa posiela ako **zjednotenie
   typov všetkých športov** – s typmi len vlastného športu server vynechal napr. „Zápas“ amerického futbalu
   (meranie 17. 11. 2026).
4. **Zápasy a trhy:** `GetWebStandardEvents {CategoryID, Top 100, Skip, IncludeLiveCategories:false, GameIds}`
   po stránkach; koniec zoznamu = `Skip ≥ UnpaginatedEventCount` (pole 3 odpovede) alebo prázdna stránka.
   Bez `From/To` vráti server všetky budúce zápasy športu.
5. **Nový typ trhu počas behu:** ak `AvailableGames` stránky obsahuje typ, o ktorý sme nežiadali, šport sa
   ešte raz stiahne s rozšíreným zoznamom (`adapter._sport`, test `test_paging_and_new_market_types`).
6. **Zrušený zápas:** chýba v úplne stiahnutom športe → `removed`. Ak prechod športu nedosiahol
   `UnpaginatedEventCount`, nič sa neodstráni (kurzy dobehnú cez `max_age`) a rozdiel ostane v `pending`.
7. **Overenie pred upozornením (`refresh`)**: PRE-MATCH `GetWebStandardEventExt {EventID}` (rovnaký strom
   ako zoznam, všetky trhy zápasu), LIVE jedna nová LIVE odpoveď.
8. **LIVE:** `Api/webapi/GetLiveEventsWL` s hlavičkou `Verify: sport <LIVE token>`,
   telo `{"ActualEvents":true,"UseLongPolling":true,"TimeStamp":0}`. Odpoveď je **vždy celý zoznam**
   (server nedrží long-poll ani pri `TimeStamp` z predošlej odpovede; 0,07–0,56 s, 82–107 KB).

## Transport a protokoly

- `PoliteHTTP` (`surebet/ingestion/transport/http.py`) – pridaná všeobecná metóda `post()` (rovnaká
  pauza, rate limit, `Retry-After`, limit veľkosti tela ako `get()`); dva pruhy `tipos prematch`/`tipos live`,
  každý `max_in_flight=1`, odstup `TIPOS_MIN_INTERVAL` (predvolene 1 s).
- Hlavičky: `Content-Type: application/json`, `Accept: application/json, text/plain, */*` (bez `Accept`
  vracia WCF XML – `tools/bet365-cdp/tipos.mjs`). Používateľský agent prehliadača netreba (overené
  priamym Pythonom). `robots.txt`: `User-agent: * / Disallow:`.
- Server je IIS 10 bez Cloudflare/anti-bot ochrany a **nekomprimuje** (ani pri `Accept-Encoding: gzip, br`);
  celá PRE-MATCH ponuka ≈ 40 MB na prechod. reCAPTCHA je vypnutá (`recaptchaSiteKey` prázdny, `CLAUDE.md`).
- Token sa pre verejné endpointy neoveruje (aj nulový token vrátil `Result 1`), chýbajúci `Token` dá
  `Result 0`. Adaptér aj tak používa vlastný token z `GetLiveInitData` ako stránka.
- 401/403 → `ApiError(blocked=True)`: vlákno sa zastaví bez ďalšieho pokusu, obe vlákna končia, zdroj je
  `blocked` až do reštartu (`adapter._loop`, test `test_unusable_states`). 429/503 → pauza podľa
  `Retry-After` v `PoliteHTTP`. `Result 0` → chyba, pauza ≥ 10 s, ďalší pokus v ďalšom cykle.

## Úvodný stav a priebežné aktualizácie

- Stránka nemá inkrementálny kanál pre PRE-MATCH ani LIVE zoznam: **každá odpoveď je úplný stav** svojho
  rozsahu. Adaptér preto nemá čo stratiť medzi správami – kontinuitu nahrádza opakovaná úplná snímka.
- `BatchBuilder` („prematch“, „live“) skladá dávky kontraktu: prvá snímka, potom delta (zmenené zápasy),
  `confirmed` (nezmenené, znovu potvrdené) a `removed`. Zmena sa zisťuje porovnaním obsahu zápasu
  (PRE-MATCH celý surový zápas + liga, LIVE `mapping.LIVE_KEYS` bez sekúnd hodín `StateTime`).
- `confirmed_at` = čas prijatia odpovede, ktorá zápas obsahovala; `max_age` PRE-MATCH = 2 × `TIPOS_CYCLE_SEC`,
  LIVE = max(10 s, 4 × `TIPOS_LIVE_SEC`). Starší kurz adaptér neposiela a store ho vyradí.
- `resync(source)` → nová snímka (test `test_snapshot_delta_removal_resync`).
- Health nepoužiteľný: `stopped` (nespustený/zastavený/mŕtve vlákno), `syncing` (ešte žiadny úplný prechod
  / LIVE odpoveď), `stale` (posledný úspech starší než `max_age`), `blocked` (401/403). Test `test_unusable_states`.

## Prečo táto stratégia

- **Priamy Python namiesto prehliadača:** verejné endpointy fungujú bez cookies a bez prehliadača
  (overené 17. 11. 2026 `requests`, aj predvolený UA). Starší zberač `tools/bet365-cdp/tipos.mjs` potreboval
  Chrome len preto, že token čítal zo stránky.
- **Celé športy so všetkými `GameIds` namiesto detailu každého zápasu:** jedna stránka Top 100 nesie všetky
  trhy zápasov (na zápas 2968621 rovnakých 109 trhov ako `GetWebStandardEventExt`), takže celá ponuka je
  ~70 požiadaviek namiesto ~1 800.
- **LIVE zoznam namiesto SignalR:** `GetLiveEventsWL` je bezstavový úplný stav (žiadne straty, jednoduchá
  obnova). SignalR `livehub` (ASP.NET SignalR 2, `subscribeToEventDetail` na jeden zápas, push
  `eventDetailChanged` = celé nahradenie) by dal všetky LIVE trhy, ale vyžaduje odber každého zápasu
  zvlášť a limity odberov nie sú známe – vedomá medzera v `Coverage.gaps`.
- Skúšané a zamietnuté: synthetic `GameIds` 18446744073709551517 (HTTP 400), `GameIds` len vlastného
  športu (chýbal hlavný trh), `UseLongPolling` LIVE (server nedrží spojenie), `Event.DetailCount` ako tvrdá
  kontrola (server sa nezhoduje sám so sebou – 3 futbalové zápasy majú v detaile o 1 trh menej) → len
  `declared_markets`.

## Znovupoužité spoločné komponenty

- `surebet/ingestion/transport/http.py` `PoliteHTTP` (+ nová všeobecná `post()`), `adapter.BatchBuilder`,
  `adapter.Item`/`Same`, `contract.*`, `semantics.py` (kľúče trhov), `testkit`, `evidence`.
- Špecifické pre Tipos: `api.py` (relácia, protobuf podmnožina, `walk()` stromu kategórií), `mapping.py`
  (športy, pravidlá trhov, stavy `OfferItemState`), `adapter.py` (prechod ponuky, LIVE slučka).
  Protobuf dekodér je vlastný (~40 riadkov), lebo projekt nemá protobuf závislosť a schéma je malá.

## Mapovanie na kontrakt

- Zápas: `id` = `Event.Id`/`ID` (rovnaké v PRE-MATCH aj LIVE), `name` = názov, `home/away` = `Name.split(" - ")`
  len pri presne jednom oddeľovači (inak `None` – dlhodobé stávky), `start` = `Date.Value` ms / ISO dátum LIVE,
  `competition` = cesta krajina / liga (LIVE `CategoryPath`), `competition_id` = ID ligy, `url` =
  `https://tipkurz.etipos.sk/zapas/{id}`, `declared_markets` = `DetailCount`/`DetailsCount`. LIVE stav
  `State 3` → `suspended`, `4` → `closed`; skóre `MainResult` sa posiela iba pre futbal (`SCORE_SPORTS`).
- Kotva párovania (WP2.A): PRE-MATCH `refs = {"sportradar": StatisticsExternalId}` (dôkaz:
  `tests.py::recorded()`, 120/156 prematch zápasov), LIVE `refs = {"sportradar": ExternalID}`
  (dôkaz: 190/190 LIVE zápasov). Rovnaký menný priestor potvrdzuje 25 zhôd
  so Synottip `external_id` (docs/matching-baseline.md §1, [M]).
- Trh: `id` = `Detail.ID` (jedinečné naprieč ponukou; kópie v skupine „NOVÉ“ sa zlúčia), `type_id` =
  `Game.ID.split("d")[0]` (napr. `19d429529976` → `19`), `name` = názov hry; stav = najhorší z hry, detailu a
  `Suspended` (`OfferItemState` 0/2 otvorený, 1/3 pozastavený, 4 uzavretý – enum zo skriptu stránky).
- Výber: `id` = `TipID`, `name` = natívny názov, `price` = `Rate` zaokrúhlený na 3 miesta, ak > 1, inak `None`
  (LIVE `State 3` s `Rate 0`).
- Pravidlo platí len pri presnom (normalizovanom) názve typu a presnej sade výsledkov; inak `note`
  (`mapping.classify`). Rovnaký `type_id` niekedy nesie viac období (typ 6 = 1./2./3. set) – rozhoduje názov.

| Šport | Typ | Názov | Semantics | Dôkaz |
|---|---|---|---|---|
| futbal, hokej, basketbal, hádzaná | 19 | Zápas | winner 3, regulation | herný plán čl. 11 (1/X/2 riadny čas, ak ponuka neuvádza inak), čl. 14 písm. a |
| futbal, hokej | 20 | Dvojtip | double_chance 3, regulation | čl. 11 dvojtip |
| futbal | 21 | Stávka bez remízy | draw_no_bet 2, regulation | legacy `surebet/providers/tipos.py:299`, neoverené (herný plán ju nedefinuje) |
| futbal, hokej | 24 | Handicap | handicap 2, regulation, line = domáci | čl. 11 písm. c/d, čl. 14 |
| futbal, hokej | 25 | Celkový počet gólov | totals 2, regulation | čl. 14 (góly len v riadnom čase) |
| futbal | 27 / 28 | „<domáci/hostia> celkový počet gólov“ | totals 2, side home/away | čl. 14 + presný názov tímu (legacy `:312`) |
| futbal | 36 | Obaja dajú gól | btts 2 | čl. 11 písm. h, čl. 14 |
| futbal | 64 / 69 | 1. polčas / 1. polčas - Počet gólov | winner 3 / totals, half1 | čl. 11 písm. e |
| hokej | 100 / 101 / 102 | Víťaz / Handicap / Počet gólov (vrátane predĺženia a nájazdov) | overtime | názov typu = výslovná výnimka; z nájazdov len rozhodujúci gól (čl. 14 písm. g) |
| basketbal | 13 | Víťaz (vrátane predĺženia) | winner 2, overtime | názov typu |
| tenis, volejbal, stolný tenis | 2 | Víťaz zápasu | winner 2, na | čl. 11 (dva výsledky), čl. 14 písm. b |
| tenis, volejbal | 6 | 1. set - Víťaz (len 1. set) | winner 2, set1 | čl. 11 písm. e |
| volejbal | 9 / 350 / 197 | Sety - Handicap / Počet setov / Celkový počet bodov | handicap sets / totals sets / totals points | čl. 11 písm. c, čl. 14 písm. b |

Herný plán: https://hp.etipos.sk/kurzove-stavky (Herný plán kurzových stávok, rovnaký text na tipos.sk).
Každý typ mimo tabuľky sa zbiera s `note` („typ trhu nie je overený“, prípadne dôvod z `KNOWN_UNMAPPED`).

## Konfigurácia, spustenie, testy

```bash
# .env
BOOKMAKERS=tipos          # vypne starší zberač TIPOS_FEED (INFO.replaces = ext:tipos)
TIPOS_CYCLE_SEC=180       # odstup začiatkov úplných PRE-MATCH prechodov (s)
TIPOS_MIN_INTERVAL=1.0    # min. odstup požiadaviek v každom pruhu (s)
TIPOS_LIVE_SEC=3          # LIVE zoznam každé 3 s; 0 = LIVE sa nezbiera (Coverage.gaps)

python -m surebet.ingestion serve                  # samostatný zber + export /odds/v1 (BOOKMAKERS z .env)
python -m surebet.main                             # scanner so zberom v tom istom procese
python -m surebet.bookmakers.tipos.tests           # testy adaptéra (offline, záznamy vo fixtures/)
python -m surebet.tests                            # všetky testy
python -m surebet.ingestion evidence tipos         # pokrytie zo záznamov
python .omp/skills/bookmaker-integration/scripts/check_integration.py tipos
```

Voľby sú aj v paneli (`web.py` `SETTINGS`); zmena vyžaduje reštart procesu.

## Ladenie

- `python -m surebet.ingestion status` – stav oboch zdrojov, deklarované vs. zozbierané. Pre Tipos vráti
  vždy kód 1: LIVE zápasy sú zámerne čiastočné (`complete=False`) a LIVE zdroj hlási známu medzeru SignalR.
  Skutočný problém je `NEPOUŽITEĽNÝ`, `pending` > 0 alebo vek potvrdenia nad `max_age`.
- `python -m surebet.ingestion explain tipos <id zápasu>` – prečo trh (ne)ide do arbitráže; `id` je číslo
  z `https://tipkurz.etipos.sk/zapas/<id>`.
- `status()` adaptéra (v `ingest_status.json`): `passes`, `live_polls`, `errors` po pruhoch, `blocked`,
  `game_types`, `http` (požiadavky, bajty, pauzy).
- `blocked` = server vrátil 401/403 – adaptér už nič neposiela; nezvyšuj frekvenciu, zisti príčinu a reštartuj.
- Veľa `fixture_suspended` v LIVE = zápasy v prestávke (`State 3`), nie chyba.

## Známe obmedzenia

- **LIVE len hlavné trhy** (zoznam), plný LIVE detail cez SignalR `livehub` nie je implementovaný.
- `GetLiveEventsWL` sa pri `TIPOS_LIVE_SEC=3` volá ~1 200× za hodinu (~100 KB, bez kompresie ≈ 120 MB/h).
  Stránka sama volá rovnaký endpoint ~každé 2 s; limit servera NEOVERENÝ dlhým behom.
- PRE-MATCH prechod ≈ 40 MB a ~70 požiadaviek; pri `TIPOS_CYCLE_SEC=180` ≈ 0,8 GB/h prenosu.
- Stávka bez remízy: význam (vrátenie vkladu pri remíze) iba z legacy kódu, herný plán ho nedefinuje.
- Tenis: skreč/diskvalifikácia = stávka kurzom 1,00 (herný plán čl. 14), iné stávkovky môžu vyhodnocovať
  inak – zvyškové riziko rovnako ako pri ostatných zdrojoch tenisu.
- `DetailCount` sa nie vždy zhoduje so skutočným počtom trhov (aj v detaile zápasu) – shortfall v
  `ingest_status.json` neznamená chybu adaptéra.
- Elektronický futbal (164) a ďalšie športy bez `mapping.SPORTS` sa zbierajú, ale neporovnávajú.
- Synottip (`synottip.sk`) beží na rovnakej platforme a rovnakých ID typov; je to iná stávkovka – vlastný
  adaptér by mohol použiť `api.py`, ale nie je súčasťou tejto integrácie.
