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
- **LIVE: všetky LIVE zápasy všetkých športov so všetkými trhmi.** Zápasy objavuje zoznam `GetLiveEventsWL`
  (len hlavné trhy, 2–4 na zápas); úplnú ponuku každého zápasu (11–119 trhov) dáva SignalR `livehub`
  (`subscribeToEventDetail`, jedno WebSocket spojenie ako web). Zápas s platným odberom má `complete=True` a
  `declared_markets` z detailu; kým odber nie je potvrdený (alebo spojenie nežije), zápas ide zo zoznamu s
  `complete=False` a medzerou v `Coverage.gaps`.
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
   `Result 3` (SessionExpired) alebo `Result 0` (odmietnutý token, 17. 11. 2026 bez tokenu) → nový token a jeden
   opakovaný pokus (`api.TiposClient.call`); opakovaný `Result 0` je chyba, token sa ale nezasekne navždy.
2. **Športy:** `Api/SportsBettingService.svc/GetWebStandardCategories` → strom šport → krajina → liga.
3. **Typy trhov športu:** `GetWebStandardEvents` s `Top 1` bez `GameIds` (raz za beh na šport) →
   `AvailableGames`. Hlavný typ športu (19 „Zápas“, 2 „Víťaz zápasu“, 13 basketbal…) v `AvailableGames`
   nie je – adaptér ho pridá z typov v zápasoch (`api.game_ids`). `GameIds` sa posiela ako **zjednotenie
   typov všetkých športov** – s typmi len vlastného športu server vynechal napr. „Zápas“ amerického futbalu
   (meranie 17. 11. 2026).
4. **Zápasy a trhy:** `GetWebStandardEvents {CategoryID, Top 100, Skip, IncludeLiveCategories:false, GameIds}`
   po stránkach; koniec zoznamu = `Skip ≥ UnpaginatedEventCount` (pole 3 odpovede), krátka alebo prázdna
   stránka. Chýbajúce/nulové `UnpaginatedEventCount` (server ho nepošle) = stránkuje sa až po krátku/prázdnu
   stránku – bez pozorovaného konca sa nič neodstraňuje (`adapter._sport`, test
   `test_missing_declared_count_pages_to_the_end`). Bez `From/To` vráti server všetky budúce zápasy športu.
5. **Nový typ trhu počas behu:** ak `AvailableGames` stránky obsahuje typ, o ktorý sme nežiadali, šport sa
   ešte raz stiahne s rozšíreným zoznamom (`adapter._sport`, test `test_paging_and_new_market_types`).
6. **Zrušený zápas:** chýba v úplne stiahnutom športe → `removed`. Odstraňuje sa len vtedy, keď bol koniec
   ponuky pozorovaný, stiahnuté všetko deklarované a `UnpaginatedEventCount` sa medzi stránkami nezmenil
   (posun stránok mohol zápas preskočiť, test `test_count_change_between_pages_blocks_removal`). Inak sa nič
   neodstráni (kurzy dobehnú cez `max_age`) a rozdiel ostane v `pending`.
6a. **Chyba jedného športu** (stránka zlyhá) prechod nezastaví: ostatné športy sa stiahnu, zlyhaný šport
   ostane v `pending` a prechod sa nehlási ako `ok` (`Health` = `stale`). 401/403 a pauza pruhu (429/503)
   prechod zastavia hneď (`adapter._sport_error`, test `test_failing_sport_does_not_abort_pass`).
7. **Overenie pred upozornením (`refresh`)**: PRE-MATCH `GetWebStandardEventExt {EventID}` (rovnaký strom
   ako zoznam, všetky trhy zápasu), LIVE jedna nová LIVE odpoveď.
8. **LIVE:** `Api/webapi/GetLiveEventsWL` s hlavičkou `Verify: sport <LIVE token>`,
   telo `{"ActualEvents":true,"UseLongPolling":true,"TimeStamp":0}`. Odpoveď je **vždy celý zoznam**
   (server nedrží long-poll ani pri `TimeStamp` z predošlej odpovede; 0,07–0,56 s, 82–107 KB).
9. **LIVE detail (SignalR 2, `adapter.py` vlákno `tipos-hub`, `signalr.py`):** `GET Api/signalr/negotiate`
   (`clientProtocol 1.5`, `connectionData [{"name":"livehub"}]`) → WebSocket `wss://…/Api/signalr/connect`
   (prvý rámec `{"C", "S": 1}`) → `GET …/start` (`{"Response":"started"}`). Volania `{"H":"livehub","M",
   "A","I"}`: `subscribeToLiveEventsCount` (R `{"Count": 59}`), `subscribeToEventDetail [17, token, id]` →
   R = **celý zápas** v tom istom tvare ako položka zoznamu, ale so všetkými trhmi (počet detailov = `DetailsCount`
   pri všetkých 5 meraných zápasoch); PRE-MATCH alebo skončený zápas → R `null`. Push
   `eventDetailChanged [17, id, celý zápas]` = úplné nahradenie (nie diff), `liveEventsCountChanged [{"Count"}]`
   zmena počtu LIVE zápasov, `unsubscribeFromEventDetail` → R `null`. Keepalive `{}` presne každých 10 s
   (`KeepAliveTimeout` 20 s z negotiate). Zdroj: HAR `tipkurz.etipos.sk-hokej-live.har`, `app.min.js`
   (`subscriptionTimeoutMs` 20 s) a meranie 17. 11. 2026 (`fixtures/hub_stream.json.gz`).

## Transport a protokoly

- `PoliteHTTP` (`surebet/ingestion/transport/http.py`) – pridaná všeobecná metóda `post()` (rovnaká
  pauza, rate limit, `Retry-After`, limit veľkosti tela ako `get()`); dva pruhy `tipos prematch`/`tipos live`,
  každý `max_in_flight=1`, odstup `TIPOS_MIN_INTERVAL` (predvolene 1 s).
- Hlavičky: `Content-Type: application/json`, `Accept: application/json, text/plain, */*` (bez `Accept`
  vracia WCF XML – `tools/bet365-cdp/tipos.mjs`). Používateľský agent prehliadača netreba (overené
  priamym Pythonom). `robots.txt`: `User-agent: * / Disallow:`.
- SignalR: negotiate/start cez LIVE pruh `PoliteHTTP` (rovnaký odstup a 401/403 = `blocked`), WebSocket cez
  `websocket-client` (už v `requirements.txt`); **jedno spojenie**, najviac `MAX_IN_FLIGHT=5` rozpracovaných
  volaní (odbery aj odhlásenia), nevybavené volanie vyprší po 20 s (`INVOKE_TIMEOUT` ako web), odmietnutý
  odber sa skúsi znova po 30 s, po výpadku spojenia nové o 10 s (`RECONNECT_SEC` ako web). WS 401/403 alebo
  negotiate 401/403 → `blocked` bez ďalšieho pokusu. Rámec `{"T":1}`/`{"D":1}`, nečitateľný rámec alebo ticho
  dlhšie než `KeepAliveTimeout` → `HubError` a nové spojenie (obnoví všetky odbery).
- Server je IIS 10 bez Cloudflare/anti-bot ochrany a **nekomprimuje** (ani pri `Accept-Encoding: gzip, br`);
  celá PRE-MATCH ponuka ≈ 40 MB na prechod. reCAPTCHA je vypnutá (`recaptchaSiteKey` prázdny, `CLAUDE.md`).
- Token sa pre verejné endpointy neoveruje (aj nulový token vrátil `Result 1`), chýbajúci `Token` dá
  `Result 0`. Adaptér aj tak používa vlastný token z `GetLiveInitData` ako stránka.
- 401/403 → `ApiError(blocked=True)`: vlákno sa zastaví bez ďalšieho pokusu, obe vlákna končia, zdroj je
  `blocked` až do reštartu (`adapter._loop`, test `test_unusable_states`). 429/503 → pauza podľa
  `Retry-After` v `PoliteHTTP`; `ApiError(paused=True)` prechod zastaví, ďalšie športy sa v ňom nepýtajú.
  `Result 0` → nový token a jeden pokus (`api.TiposClient.call`); ak zlyhá znova, je to chyba jedného športu:
  prechod pokračuje ďalším športom, pauza ≥ 10 s až do ďalšieho cyklu (`adapter._sport_error`).

## Úvodný stav a priebežné aktualizácie

- PRE-MATCH a LIVE zoznam nemajú inkrementálny kanál: **každá odpoveď je úplný stav** svojho rozsahu,
  kontinuitu nahrádza opakovaná úplná snímka.
- LIVE detail: odber = úplná snímka zápasu, každý push = celý nový stav zápasu, takže stratená správa sa
  opraví nasledujúcou. Tichý zápas (prestávka, bez zmien) server neposiela – platnosť detailu drží živé
  spojenie (rámec aspoň raz za `live_max_age`), **kontrola proti zoznamu** a nový odber po `REFRESH_SEC=120 s`
  (nový odber na tom istom spojení vráti čerstvé R – overené). Kontrola: ak má detail pri niektorom trhu zoznamu
  iný kurz, iný stav (zápasu, typu, detailu, `Suspended`, kurzu) alebo trh vôbec nemá a nezhoda trvá aspoň
  `LIST_LAG_SEC=5 s` bez akejkoľvek správy servera o zápase, ide o stratenú správu → zápas hneď zo zoznamu a nový
  odber (`lagging`). Krátka nezhoda je bežná v oboch smeroch (meranie 17. 11. 2026, 63 odberov, 150 s, 1 266
  zmien kurzov v zozname, všetky dorazili aj cez SignalR): detail predbieha zoznam o medián 1,6 s, ~10 % zmien
  však zoznam ukáže skôr, najviac o 2,3 s. Pôvodné pravidlo „detail starší ako 2 s s iným kurzom“ preto hlásilo
  ~30 falošných strát za 2,5 min. Kým nezhoda trvá, zoznam sa pýta každé `TIPOS_LIVE_SEC`.
- Kým detail pokrýva všetky LIVE zápasy a nič nie je podozrivé, zoznam sa pýta len raz za `HUB_LIST_SEC=15 s`
  (objavovanie nových a skončených) alebo hneď po `liveEventsCountChanged`; inak každé `TIPOS_LIVE_SEC`. Zápas,
  ktorý zo zoznamu zmizne, ide ako `removed` a odhlási sa (aj keď je práve rozpracované jeho volanie – po jeho
  vypršaní).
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
- **LIVE zoznam + SignalR detail:** zoznam je bezstavový úplný stav (objavovanie, záloha, kontrola straty),
  SignalR jediný zdroj všetkých LIVE trhov (stránka berie LIVE detail len odtiaľ – HAR a `app.min.js`). Push je
  celý zápas, takže netreba skladať diffy ani sekvencie.
- Skúšané a zamietnuté: synthetic `GameIds` 18446744073709551517 (HTTP 400), `GameIds` len vlastného
  športu (chýbal hlavný trh), `UseLongPolling` LIVE (server nedrží spojenie), `Event.DetailCount` ako tvrdá
  kontrola (server sa nezhoduje sám so sebou – 3 futbalové zápasy majú v detaile o 1 trh menej) → len
  `declared_markets`.

## Znovupoužité spoločné komponenty

- `surebet/ingestion/transport/http.py` `PoliteHTTP` (+ nová všeobecná `post()`), `adapter.BatchBuilder`,
  `adapter.Item`/`Same`, `contract.*`, `semantics.py` (kľúče trhov), `testkit`, `evidence`.
- Špecifické pre Tipos: `api.py` (relácia, protobuf podmnožina, `walk()` stromu kategórií), `mapping.py`
  (športy, pravidlá trhov, stavy `OfferItemState`), `signalr.py` (minimálny klient SignalR 2 – projekt žiadny
  nemá; `ingestion/transport` má SockJS/STOMP a Socket.IO, nie SignalR), `adapter.py` (prechod ponuky, LIVE
  slučka, správa odberov).
  Protobuf dekodér je vlastný (~40 riadkov), lebo projekt nemá protobuf závislosť a schéma je malá.

## Mapovanie na kontrakt

- Zápas: `id` = `Event.Id`/`ID` (rovnaké v PRE-MATCH aj LIVE), `name` = názov, `home/away` = `Name.split(" - ")`
  len pri presne jednom oddeľovači (inak `None` – dlhodobé stávky), `start` = `Date.Value` ms / ISO dátum LIVE,
  `competition` = cesta krajina / liga (LIVE `CategoryPath`), `competition_id` = ID ligy, `url` =
  `https://tipkurz.etipos.sk/zapas/{id}`, `declared_markets` = `DetailCount`/`DetailsCount`. LIVE stav
  `State 3` → `suspended`, `4` → `closed`; skóre `MainResult` sa posiela iba pre futbal (`SCORE_SPORTS`).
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
| futbal, hokej, hádzaná | 20 / 66 / 82 / 117 | Dvojtip (zápas, polčas, tretina) | double_chance 3, regulation | čl. 11/6 (riadny čas, ak ponuka neuvádza inak) |
| futbal, hokej, hádzaná | 21 / 67 / 83 / 112 / 188 | Stávka bez remízy (zápas, polčas, tretina, štvrtina) | draw_no_bet 2, regulation (period podľa názvu) | herný plán ju nedefinuje; stavy plnej výhry = víťazstvo v riadnom čase (čl. 14/2a + 14/7; OT trhy majú „vrátane predĺženia“ v názve; záznamy: kurz DNB < kurz 1/X/2 tej istej strany 104/104, hokej ±2,5 %); legacy `providers/tipos.py:299` |
| futbal, hokej, basketbal, hádzaná | 24 | Handicap | handicap 2, regulation, line = domáci | čl. 11 písm. c/d, čl. 14 |
| futbal, hokej, basketbal, hádzaná | 25 | Celkový počet gólov / bodov | totals 2, regulation | čl. 14 (góly/body len v riadnom čase) |
| futbal, hokej, hádzaná, volejbal | 27 / 28 | „<domáci/hostia> celkový počet gólov/bodov“ | totals 2, side home/away | čl. 14 + presný názov tímu (legacy `:312`) |
| futbal, hokej | 36 | Obaja dajú gól | btts 2, regulation | čl. 11 písm. h, čl. 14 |
| futbal, basketbal, hádzaná | 64 / 81 | 1./2. polčas | winner 3, half1/half2, regulation | čl. 11 písm. e (úsek) |
| futbal | 74 / 94 | 1./2. polčas - Obaja dajú gól | btts 2, half1/half2 | čl. 11 písm. e/h |
| futbal, basketbal, hádzaná | 68 / 69 / 85 / 89 / 70 / 71 (futbal aj 90 / 91) | 1./2. polčas - Handicap / Počet (gólov/bodov) / TímX počet gólov/bodov | handicap/totals, half1/half2, regulation; 70/71/90/91 domáci/hostia | čl. 11 písm. e + čl. 14; Tím1 = domáci podľa kurzov/čiar proti pomenovaným tímom 27/28 (futbal 38/38) a 184/185 (basketbal 9/9) |
| volejbal, stolný tenis | 196 / 265–266, 279–280 | Body - Handicap / 1. set - Body handicap / Počet bodov | handicap/totals points, set{p} | čl. 11 písm. e, čl. 14 písm. b; E_HC_MONO záznamy |
| tenis | 3 / 4 / 7 / 9 / 175 | Gemy - Handicap / Celkový počet gemov / 1. set - Počet gemov / Sety - Handicap / 1. set - Gemy handicap | handicap/totals games/sets, set1, na | čl. 11 písm. c/d, čl. 14 písm. b; monotonie záznamov |
| basketbal | 182 / 183 / 184 / 185 | Handicap / Počet bodov / „<tím> počet bodov“ (vrátane predĺženia) | handicap 2, totals 2, overtime | názov typu; E_OT |
| basketbal | 187 / 189–192 / 243–246 | 1.–4. štvrtina / - Handicap / - Počet bodov | winner 3 / handicap / totals, quarter{p}, regulation (189/191, 243/244/245 pripevnené na konkrétny názov typu) | úsek zápasu, názov typu |
| futbal, hokej, basketbal | 22 | Handicap a:b | handicap 3 (európsky), line = a−b, regulation (futbal/hokej), hokej rt_ prefix | čl. 11 písm. c; záznamy: kurz Tím 1(a:b) vs 1X2 |
| futbal | 169 / 487 | 1./2. polčas - Handicap a:b | handicap 3, half1/half2 | čl. 11 písm. c + úsek |
| hokej | 105 / 107–109 / 110 / 113–115 | 1.–3. tretina / - Počet gólov / - Obaja dajú gól / - Handicap | winner 3 / totals / btts / handicap, period{p}, regulation (107–109, 113–115 pripevnené na konkrétny názov typu) | čl. 11 písm. e/h + čl. 14 |
| tenis, volejbal, stolný tenis | 6 / 277 | 1.–N. set - Víťaz / set | winner 2, set{p}, na | čl. 11 písm. e; typ 6 nesie všetky sety |
| hokej | 100 / 101 / 102 | Víťaz / Handicap / Počet gólov (vrátane predĺženia a nájazdov) | overtime | názov typu = výslovná výnimka; z nájazdov len rozhodujúci gól (čl. 14 písm. g) |
| basketbal | 13 | Víťaz (vrátane predĺženia) | winner 2, overtime | názov typu |
| tenis, volejbal, stolný tenis | 2 | Víťaz zápasu | winner 2, na | čl. 11 (dva výsledky), čl. 14 písm. b |
| futbal, hokej, hádzaná | 23 | Víťazný rozdiel | margin 1, match, regulation, goals; roly „X“=0:0, „Tím 1 o N“=N:N, „Tím 2 o N“=-N:-N, „o A-B“, „o N+“ | čl. 11/8/a + 14/2a + 14/7; záznamy: lacnejšia strana „o 1“/„o 1-5“ = favorit 1/X/2 v 53/53, kurz „X“ ≈ kurz „X“ typu 19 (Δ≤0,45); Tím1=domáci (E_TIM) |
| basketbal | 495 | Víťazný rozdiel (vrátane predĺženia) | margin 1, match, overtime, points; residuálne „Iný“ bez roly | čl. 11/8/a; „vrátane predĺženia“ v názve (ako 13/182/183); záznamy: favorit „o 1-5“/„o 6+“ sedí s typom 19 v 10/10 |
| futbal | 29 / 32 | Presný počet gólov / Rozpätie gólov | range 1, match, regulation, goals; roly „0“=0:0, „A-B“=A:B, „N+“=N: | čl. 11/8/h + 14/7; záznamy: kurz „0“ == „Pod (0.5)“ typu 25 v 57/57; „0-1“ == „Pod (1.5)“ v 38/38 |
| futbal | 72 / 92 | 1./2. polčas - Presný počet gólov | range 1, half1/half2, regulation, goals | čl. 11/8/h + 14/7 + úsek; záznamy: kurz „0“ == polčasový „Pod (0.5)“ v 38 (1.) a 19 (2.) |
| futbal | 30 / 31 | „<domáci>/<hostia> presný počet gólov“ | range 1, match, regulation, goals, side home/away | čl. 11/8/h; názov = meno tímu (ako 27/28); záznamy: kurz „0“ == tímový „Pod (0.5)“ v 19+19 trhoch |
| futbal, hokej, hádzaná, basketbal | 44 | 1x2 a celkový počet gólov/bodov | combo (winner 3 × totals), regulation; hokej/hádzaná/basketbal kľúč `x:h2h_regtime&rt_…` | čl. 11 (jeden trh ponuky) + 11/6 + 14/2a + 14/7; kurzová konzistencia (nižšie) |
| futbal | 78 / 248 | 1./2. polčas - výsledok a počet gólov | combo (winner 3 × totals), half1/half2 | ako 44 + čl. 11 písm. e |
| futbal | 42 / 77 / 247 | (1./2. polčas -) výsledok a obaja dajú gól | combo (winner 3 × btts) | ako 44 + čl. 11 písm. h |
| futbal | 43 | Počet gólov v zápase a obaja dajú gól | combo (totals × btts) | ako 42 |
| futbal | 484 / 485 | 1. polčas / zápas a počet gólov (v zápase / v 1. polčase) | combo (winner half1 × winner × totals match/half1); 12–18 výsledkov | ako 78; Tipos vynecháva presne logicky nemožné kombinácie (overené v 133/133 trhoch) |
| hokej | 430 / 431 / 438 / 439 / 441 / 442 | 1.–3. tretina - „<domáci/hostia> počet gólov“ | totals 2, period{p}, regulation, goals, side home/away | čl. 11 písm. e + čl. 14; názov typu = presné meno tímu, prvý uvedený tím domáci v 11/11 trhov na typ (`mapping.E_PERIOD_TEAM`) |
| basketbal | 194 / 195 | 1. štvrtina - „<domáci/hostia> počet bodov“ | totals 2, quarter{p}, regulation, points, side home/away | ako 184/185 + čl. 11 písm. e; prvý uvedený tím domáci v 33/33 trhoch |
| basketbal | 497 | 1. štvrtina - Víťazný rozdiel | margin 1, quarter1, regulation, points; roly „Tím X o N+“, reziduálne „Iný“ bez roly | čl. 11/8/a + čl. 14/7; štvrtina bez predĺženia, cena „Tím 1 o 3+“ sedí s favoritom typu 19 (11/11) |
| tenis | 170 / 171 | „<prvý/druhý hráč> počet gemov“ | totals 2, match, na, games, side home/away | čl. 14; názov typu = presné meno hráča, čiara hráča A + B v rozsahu čiar typu 4 (11/11 zápasov, `mapping.E_PLAYER_GAMES`) |
| tenis | 350 | Počet setov | totals 2, match, na, sets | čl. 14 písm. b; rovnaký natívny typ ako volejbal 350, výsledky „Pod/Nad (2.5)“ |
| basketbal | 2370 / 2372 | 1. štvrtina / 1. polčas - Výsledok a počet bodov | combo (winner 3 × totals), quarter1 / half1, regulation | ako 78 + čl. 11 písm. e; marginály = samostatný typ 187 / 64 do 1,9 p. b. a počet bodov úseku pri tej istej čiare do 0,2 p. b. (20/20); handicap × počet (2371/2373) bez významu |
| futbal, hádzaná | 46 | 1. polčas / zápas | combo (winner half1 × winner); 9 výsledkov „Tím 1 / Tím 1“ … „Tím 2 / Tím 2“ | čl. 11 písm. e; marginály kombinácií = samostatný 1. polčas (64) a zápas (19) do 3,0 p. b. v 34/34 trhoch (`mapping.E_HTFT`); basketbal 46 bez významu (zástupné ceny remíz, predĺženie) |

Herný plán: https://hp.etipos.sk/kurzove-stavky (Herný plán kurzových stávok, rovnaký text na tipos.sk).
Každý typ mimo tabuľky sa zbiera s `note` („typ trhu nie je overený“, prípadne dôvod z `KNOWN_UNMAPPED`).

Intervalové trhy (víťazný rozdiel, presný počet/rozpätie gólov) nesú význam v každom výbere: rola
„od:do“ podľa názvu výsledku (`mapping._interval_of`). Bez roly smie ostať iba reziduálny výber
(„Iný“/„Iné‘ z `mapping._RESIDUAL`); akýkoľvek iný nerozpoznaný názov odmieta celý trh (fail closed).
Most reziduál spočíta ako `role_less` a do arbitráže neposiela; trh bez jediného intervalu = bez významu. Viac variantov jedného typu (hrubá/jemná granularita, napr. tri „Presný počet gólov“) zlučuje
most: spoločný interval dvoch trhov = ten istý trh, kurzy sa zrazia na vyšší (`bridge._rows`).

Kombinované trhy (44, 78, 248, 42, 77, 247, 43, 484, 485, 46, 2370, 2372) sú jeden trh ponuky, nie BetBuilder (čl. 14/16/q
sa na ne nevzťahuje). Názov výsledku = tokeny častí v poradí častí oddelené „/“ alebo „ a “ („X / Tím 1 a pod
(1.5)“); neznámy token, iný počet tokenov, dve rôzne čiary alebo celá čiara odmietnu celý trh. Rola = tokeny
spojené „+“ (`draw+home+under`), kľúč `x:<časť>&<časť>`. Engine žiada presne logicky možné výsledky
(`markets.combo_outcomes`); trh s chýbajúcim možným výsledkom sa neporovnáva. Dôkaz významu
(`tests.test_combo_price_consistency`): marginála normalizovaných implied pravdepodobností sa zhoduje so
samostatným trhom toho istého zápasu (1/X/2, počet gólov pri rovnakej čiare, BTTS, polčasy) do 3,1 p. b.;
prehodené strany alebo nad/pod by dali 87–89 p. b. Dvojtip × góly/BTTS (53, 54, 246, 249, 482, 483) sú
prekrývajúce sa výsledky, nie rozklad – `KNOWN_UNMAPPED`; rovnako 486 (polčas/zápas × presný počet), 481
(polčas/zápas presné skóre), 26 (1. gól a výsledok), 45 (presné skóre bez reziduálu), 55 (Multigóly: kurzy
nesedia s typom 29), 33 (odd/even), 173 (presný počet setov – interval v setoch) a 496 (bodový medzník).

## Konfigurácia, spustenie, testy

```bash
# .env
BOOKMAKERS=tipos          # vypne starší zberač TIPOS_FEED (INFO.replaces = ext:tipos)
TIPOS_CYCLE_SEC=180       # odstup začiatkov úplných PRE-MATCH prechodov (s)
TIPOS_MIN_INTERVAL=1.0    # min. odstup požiadaviek v každom pruhu (s); nominál aj tvrdý strop
TIPOS_INITIAL_RPS=        # štart adaptívneho tempa; prázdne = 1/TIPOS_MIN_INTERVAL a bez rastu
TIPOS_ADAPTIVE_CEILING_RPS=  # prevádzkový strop rastu (≤ TIPOS_HARD_MAX_RPS)
TIPOS_HARD_MAX_RPS=       # explicitné povolenie vyššieho stropu; bez neho sa tempo nezvýši
TIPOS_RATE_WINDOW_SEC=    # hodnotiace okno 60–3600 s, predvolene 900
TIPOS_RATE_STATE=native_rate.json   # stav tempa/backoffu podľa zdroja a pruhu (CWD služby)
TIPOS_LIVE_SEC=3          # LIVE zoznam každé 3 s; 0 = LIVE sa nezbiera (Coverage.gaps)
# LIVE má vlastný pruh a vlastný envelope: TIPOS_LIVE_INITIAL_RPS/_ADAPTIVE_CEILING_RPS/_HARD_MAX_RPS/_RATE_WINDOW_SEC

python -m surebet.ingestion serve                  # samostatný zber + export /odds/v1 (BOOKMAKERS z .env)
python -m surebet.main                             # scanner so zberom v tom istom procese
python -m surebet.bookmakers.tipos.tests           # testy adaptéra (offline, záznamy vo fixtures/)
python -m surebet.tests                            # všetky testy
python -m surebet.ingestion evidence tipos         # pokrytie zo záznamov
python .omp/skills/bookmaker-integration/scripts/check_integration.py tipos
```

Voľby sú aj v paneli (`web.py` `SETTINGS`); zmena vyžaduje reštart procesu.

**Dávkový PREMATCH a LIVE sú oddelené pruhy.** PREMATCH robí jeden úplný prechod ponukou (katalóg + stránkované `GetWebStandardEvents`) raz za `TIPOS_CYCLE_SEC`; nominál je 1/s (`TIPOS_MIN_INTERVAL`) a čas prechodu sa meria ako tlak len vtedy, keď skutočne prekročí `TIPOS_CYCLE_SEC` (vtedy hrozí starnutie kurzov). LIVE zoznam má vlastný `PoliteHTTP` pruh s vlastným počiatočným/stropným tempom; tlak sa hlási, keď odpoveď prekročí svoj `TIPOS_LIVE_SEC`/`HUB_LIST_SEC` interval. Žiadna umelá požiadavka sa nepridáva. Bez explicitných `TIPOS_*_HARD_MAX_RPS`/`_INITIAL_RPS`/`_ADAPTIVE_CEILING_RPS` zostáva `current == initial == hard` a platí pôvodné spomalenie/obnova (každé zlyhanie zdvojnásobí odstup, po 20 úspechoch 0,8× k nominálu; 429/503 podľa Retry-After); regulátor vtedy môže len spomaliť pri skoku p95. S explicitným envelope sa tempo zvýši až po dvoch zdravých tlakových oknách (≥20 vzoriek, ≥98 % úspešnosť, ≥80 % využitie, ≥50 % vzoriek s tlakom), najviac +15 %/+0,5 rps; po zdravom vyťaženom okne sa najprv vráti k `initial_rps`. Zníži sa o 25 % po 3 prechodných chybách, pri ≥5 % chýb v okne alebo skoku p95 nad `max(1,8× základňa, základňa + 150 ms)`. `current`, `ceiling`, `backoff`, základňa latencie a história sú v `TIPOS_RATE_STATE` podľa zdroja a pruhu a prežijú reštart; metriky sú v `status()["http"]["prematch"]["adaptive_rate"]` (LIVE pruh v `["live"]`). 401/403/407 a explicitná výzva sú fail closed (aj bez STOP súboru), 429 zostáva terminálne len s nasadeným `SUREBET_NATIVE_STOP_FILE`.

## Ladenie

- `python -m surebet.ingestion status` – stav oboch zdrojov, deklarované vs. zozbierané. LIVE `čaká:
  {'fixtures': N}` = N LIVE zápasov bez platného SignalR detailu (dôvod v `gaps`). Skutočný problém je
  `NEPOUŽITEĽNÝ`, trvalé `pending` > 0 alebo vek potvrdenia nad `max_age`.
- `python -m surebet.ingestion explain tipos <id zápasu>` – prečo trh (ne)ide do arbitráže; `id` je číslo
  z `https://tipkurz.etipos.sk/zapas/<id>`.
- `status()` adaptéra (v `ingest_status.json`): `passes`, `live_polls`, `errors` po pruhoch, `blocked`,
  `game_types`, `http` (požiadavky, bajty, pauzy) a `hub`: `up`, `frame_age`, `subscribed`, `detail`
  (zápasy z detailu), `no_offer` (odmietnuté zápasy bez trhu aj v zozname), `in_flight`, `connects`, `frames`,
  `chars`, `pushes`, `refused`, `errors`, `timeouts`, `resubscribes`, `lagging` (stratené správy odhalené
  zoznamom), `ignored`.
- `blocked` = server vrátil 401/403/407 alebo API presmerovalo (3xx, `redirects=False`) – adaptér už nič
  neposiela; na serveri s `SUREBET_NATIVE_STOP_FILE` zapíše `ACCESS-STOP` (dôvod vrátane cieľa presmerovania
  bez query), ktorý zmaže iba človek. Nezvyšuj frekvenciu, zisti príčinu, až potom marker zmaž a reštartuj.
- **Autorizácia je výhradne cez proxy.** Chýbajúci alebo `enabled=false` záznam v platnom `proxies.json`,
  ako aj produkčný profil bez `SUREBET_PROXIES_FILE` a bez centrálnej proxy, vráti trasu `blocked:*`
  (`proxy_entry_missing_or_disabled` / `proxy_required`); adaptér nikdy neopustí priamu trasu. Proxy je
  oddelená od ľudského oprávnenia: doložené oprávnenie samé zber nespustí.
- Veľa `fixture_suspended` v LIVE = zápasy v prestávke (`State 3`), nie chyba.

## Známe obmedzenia

- Limit počtu odberov na spojenie servera nie je známy; meranie: všetky LIVE zápasy naraz (~70) bez plošného
  odmietnutia. Server vracia `R: null` (počíta `refused`, nový pokus každých 30 s) pre zápasy, ktoré LIVE zoznam
  ešte nesie, ale web pri nich píše „Udalosť už nie je aktívna“ (skončené, mŕtve snookerové zápasy; 17. 11. 2026
  3033578 takto 21 min 45 s, 3026294 13 min a opakovane). Taký zápas bez trhu aj v zozname (`DetailsCount` 0, bez skupín) je
  úplný s 0 trhmi (`no_offer`) a nedrží `pending`; odmietnutý zápas s trhmi v zozname ostáva neúplný
  (`test_hub_refused_event_without_offer`). Web sám odoberá len otvorený zápas.
- 17. 11. 2026 17:03–17:08:40 Tipos odmietal odber všetkých zápasov, `GetLiveInitData` vracal `Result 0` bez
  tokenu a web hlásil „Chyba otvorenia webu“. Zber išiel zo zoznamu (`complete=False`, `pending`) a po výpadku
  sa detail obnovil sám na tom istom spojení a s tým istým tokenom.
- `GetLiveEventsWL` (~100 KB, bez kompresie) sa volá každé `TIPOS_LIVE_SEC=3` s (~1 200× za hodinu ≈ 120 MB/h);
  15 s platí, keď detail pokrýva všetky zápasy okrem `no_offer` (pred opravou ho trvalo blokovali neaktívne
  zápasy zo zoznamu: beh 2 80 volaní za 5 min 25 s). Stránka sama volá rovnaký endpoint ~každé 2 s.
- SignalR so všetkými LIVE zápasmi (~70) prenesie ~70 KB/s ≈ 250 MB/h (meranie 17. 11. 2026, 1 555 rámcov
  za 5 min 25 s). Limit servera ani dlhý beh (hodiny) NEOVERENÉ.
- PRE-MATCH prechod ≈ 40 MB a ~70 požiadaviek; pri `TIPOS_CYCLE_SEC=180` ≈ 0,8 GB/h prenosu.
- 30. 11. 2026 od 12:28 API pre IP servera (77.234.240.248) odpovedalo 302, 302 → blog „Pracujeme na
  vylepšeniach“ a koreň `tipkurz.etipos.sk` aj mobilného `tipkurzm.etipos.sk` 302 → `offline.etipos.sk`, kým zo slovenskej
  mobilnej IP web súčasne fungoval a `moj.etipos.sk` odpovedal 200 aj serveru. Ide teda o bránu prístupu pre
  IP/sieť servera, nie o globálnu údržbu. Predtým `requests` presmerovanie sledoval (POST → GET blogu, ~141 KB
  HTML), chyba sa tvárila ako `invalid_json` a zdroj to skúšal každých ~3–6 min. Dnes je 3xx fail closed.
  Príčina rozhodnutia prevádzkovateľa nie je známa; zber prenášal ~0,6–0,8 GB/h bez kompresie.
- Stávka bez remízy: význam (vrátenie vkladu pri remíze) iba z legacy kódu, herný plán ho nedefinuje.
- Tenis: skreč/diskvalifikácia = stávka kurzom 1,00 (herný plán čl. 14), iné stávkovky môžu vyhodnocovať
  inak – zvyškové riziko rovnako ako pri ostatných zdrojoch tenisu.
- `DetailCount` sa nie vždy zhoduje so skutočným počtom trhov (aj v detaile zápasu) – shortfall v
  `ingest_status.json` neznamená chybu adaptéra.
- Elektronický futbal (164) a ďalšie športy bez `mapping.SPORTS` sa zbierajú, ale neporovnávajú.
- Synottip (`synottip.sk`) beží na rovnakej platforme a rovnakých ID typov; je to iná stávkovka – vlastný
  adaptér by mohol použiť `api.py`, ale nie je súčasťou tejto integrácie.

## Wave 1 – dvojvrstvový PRE-MATCH zber, zdieľané kontrakty a optimalizácie (5. 12. 2026, offline)

Nasledujúce zmeny sú implementované a overené **výhradne offline** na vetve `feat/tipos-v2-offline` (základ `5b377907e7624d69e6031f7f9f26220c5308bc7f`). Statická politika už `ACCESS-STOP` neuvádza (marker po pôvodnej manuálnej obnove nie je prítomný); ľudské oprávnenie je oddelené od dostupnej proxy. Nový runtime STOP zapíše transport a zmaže ho iba človek po overení prístupu.

- **Dvojvrstvový PRE-MATCH zber (`adapter.py`):**
  - **Rýchla vrstva (`fast_cycle()`, `TIPOS_FAST_CYCLE_SEC`, predvolene `0` pre spätnú kompatibilitu, odporúčané `45 s` pre budúcu produkčnú aktiváciu):** dopytuje `GetWebStandardEvents` s dynamickými `GameIds` z `mapping.classified_game_ids(sport_id)` pre klasifikované športy (príp. priorizované C3 overlapom). Odpoveď je **čiastočná a aditívna**: aktualizuje a potvrdí **iba vrátené trhy** s vlastným `market.confirmed_at = at` a `extra["confirmed_by_fixture"] = False`, nikdy neobnoví čas ostatných trhov ani neodstráni neprítomné trhy a chráni proti oneskoreným odpovediam (`request_started_at` voči poslednému autoritatívnemu prechodu cez `merge_partial_and_authoritative`).
  - **Úplná vrstva (`cycle()`, `TIPOS_CYCLE_SEC`):** zachováva kompletný zber všetkých non-SRL športov, súťaží, zápasov a trhov (`Collect all, classify few`). Len úplný a konzistentný prechod športu je autoritatívny pre odstraňovanie zrušených zápasov/trhov. Anti-starvation obmedzenie zaručuje, že rýchle prechody nikdy nevyhladujú úplný prechod.
- **Bezpečné stránkovanie (`page` konfigurovateľné, predvolene `PAGE = 100`, bezpečne testovateľné pre `PAGE = 200`):** krok `skip` sa posúva o skutočne vrátený `len(rows)` (nie napevno o `self.page`), takže pri prípadnom strope servera pod vyžiadaným `Top` nedôjde k predčasnému ukončeniu stránkovania ani strate zápasov.
- **Pamäťová a dekódovacia optimalizácia (`api.py`, `adapter.py`, `mapping.py`):**
  - Z protobuf schémy `Game` odstránené nikdy nečítané pole `13: Info` (154 KB UTF-8 na 155 zápasov v záznamoch).
  - `_items["prematch"]` a `_items["live"]` uchovávajú kompaktný 16-bajtový `blake2b` podpis namiesto kópií surových dekódovaných JSON slovníkov (predtým držaných duplicitne spolu s `Fixture` v `OddsStore`) + internovanie opakujúcich sa reťazcov. Merané na 155 zápasoch: aktuálna RAM klesla z `28,09 → 15,26 MiB` (**-45,7 %**), špička `28,13 → 16,96 MiB` (**-39,7 %**) bez straty jediného poľa kontraktu.
- **Pripravenosť na kompresiu (`api.py`):** pridaná štandardná hlavička `Accept-Encoding: gzip, deflate` (plus kompatibilita s `requests`/`urllib3`) bez zmeny predpokladu, že IIS 10 historicky odpovedal nekomprimovane – reálna kompresia ostáva na budúce autorizované overenie.
- **Vylúčenie SRL (`mapping.is_srl_category`, `mapping.is_srl_event`, `adapter.py`):** včasné vyradenie na úrovni katalógu aj zápasu (`exclude_srl=True`), korektné stiahnutie predtým uložených SRL zápasov (`removed`) bez vymazania histórie, zachovanie skutočnej ligy `1. SRL` a e-športov.
- **Spotrebované Wave 0 kontrakty:**
  - **C1 (`contract.py`):** per-market `confirmed_at`, `confirmed_by_fixture=False`, `is_srl_fixture`, `OfferItemState` (číselný kurz nikdy neprepíše stav `suspended`/`closed`).
  - **C2 (`freshness.py`):** `PrematchFreshnessPolicy` – režim `legacy` (predvolený) aj `unified_300s` (300 s TTL kandidáta bez vlastnej TTL autority adaptéra).
  - **C3 (`overlap.py`):** `OverlapConsumer` + `select_capacity_aware_batch` pre prioritizáciu prekrývajúcich sa športov/udalostí a reportovanie nestihnutých cieľov v `status()["capacity"]`.
  - **C4 (`refresh.py` / `adapter.py`):** `refresh(fixture_id, *, market_ids=None, deadline_ms=None, force_fresh=False)` nad `GetWebStandardEventExt` s okamžitým fail-closed výsledkom pri `ACCESS-STOP`/`blocked`/nepripojenej proxy (0 upstream volaní) a kontrolou skutočného nového potvrdenia v dátach.
  - **C5 (`transport/pool.py`):** `SourceCapabilities`, `merge_partial_and_authoritative`, konzervatívny strop `workers` (predvolene 1, max 2).
  - **C7/C8 (`bookmaker_config.py`):** čítanie konfigurácie a proxy (`ProxySpec`), fail-closed pri nepodporovanej/nepriradenej proxy bez fallbacku na direct; žiadne utajované údaje v `status()["proxy"]`.
  - **C9/C10 (`adapter.status()`, `mapping.collect_review_evidence()`):** zdieľané operačné stavy/dôvody a zoskupené dôkazy neklasifikovaných trhov pre spoločnú Review Queue.
  - **C13 (`deeplink.py`):** `DEEP_LINK_CAPABILITIES` (`event_link=True` pre `https://tipkurz.etipos.sk/zapas/<id>`, `market_link=False`, `prefill_betslip=False`) + `resolve_event_link()` s validáciou domény a bez tokenov/hesiel.
- **Požiadavky na zmeny u vlastníkov zdieľaných vrstiev (neimplementované lokálne pre rešpektovanie hraníc vlastníctva):**
  1. **Shared Core (`surebet/ingestion/store.py`):** pri `Batch.confirmed` zatiaľ `OddsStore` posúva len `Fixture.confirmed_at`, nie per-market `m.confirmed_at`; pre čisto nezmenené potvrdenia čiastočných (fast-layer) trhov adaptér preto emituje aktualizovaný `Fixture` v `Batch.fixtures` (korektné, no v budúcnosti je možné pridať `market_confirmed` do `Batch` na ďalšie zníženie veľkosti delty).
  2. **Shared Core (`surebet/bookmaker_config.py` / `surebet/config.py`):** po integrácii vystaviť konfiguračné kľúče pre Tipos `fast_cycle_sec`, `page` (predvolene 100), `exclude_srl` a `freshness_mode` v centrálnom schema loader-i a `PoliteHTTP` napojiť na reálny `ProxySpec` transport (dnes fail-closed guard v adaptéri).
  3. **Matching (`surebet/matching/`):** pri budúcom porovnaní sesterských feedov Tipos/Synottip spotrebovať natívne `type_id`, `confirmed_at` a `OfferItemState` (spoločná platforma neznamená automaticky zhodné ceny).
