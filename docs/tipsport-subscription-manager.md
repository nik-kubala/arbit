# Správca detailných odberov Tipsport: reálne zistenia vs. lokálny Socket.IO mock

Tento dokument prísne oddeľuje fakty doložené zo skutočných záznamov prehliadača na Tipsport.sk (`[reálne]`) od syntetických meraní nad lokálnym prototypom správcu odberov (`surebet/tipsport_feed/sub_manager.py`, `sio_mock.py`, `sub_bench.py`, `e2e_lifecycle.py`) (`[mock]`). Žiadne lokálne meranie na `127.0.0.1` nie je dôkazom kapacity, limitov ani správania produkčného servera Tipsportu.

---

## 1. Potvrdené zo skutočných záznamov Tipsportu

### Doložené fakty z archívov (`docs/tipsport-observations.md`, zistenia 11, 45–47, 49)

- **[reálne] Multiplexing predzápasových `MID<id>sk` namespaces na jednom fyzickom sockete** (`assets/PM-report.json`, zistenie 47; počty prepočítané z `evidence.records`):
  - Jeden fyzický WebSocket (`socket = 36525.1283`) niesol počas jednej relácie karty **371 rôznych namespaces**, z toho **365× `MID<id>sk`**, a odoslal **373× `42/MID<id>sk,["JOIN_ROOM",{"room":"ODDS"}]`**.
  - Ten istý fyzický socket prežil SPA navigácie karty `/live/tenis-43` → `/kurzy` → `/kurzy/futbal-16` → `/kurzy/dnes` (generácie 1–4 bez `page_load`); po znovunačítaní na `/kurzy/tenis-43` vznikol nový socket `36525.2426`.
  - Pri SPA odchode zo športového zoznamu klient odoslal hromadné odhlásenia `41/MID<id>sk,` (**301 odoslaných disconnectov**); server na ne neposlal žiadnu odpoveď `41/MID<id>sk,`.
- **[reálne] Zloženie namespaces na LIVE detailovej karte vs. LIVE prehľade** (`assets/report (2).json`, zistenia 45–46; `assets/LIVE-report.json`, zistenie 47):
  - Otvorená karta LIVE detailu (`/live/zapas/…/<id>`) používa jeden fyzický WebSocket so **6 namespaces**: `B`, `S…` (anonymizované `Sredacted`), `LEIsk`, `LMEGIsk`, `F_MATCH<id>` a `LMJPID<id>sk`.
  - Karta LIVE prehľadu (`/live`, `/live/<šport>`) odoberá iba 4 prehľadové namespaces (`B`, `Sredacted`, `LEIsk`, `LMEGIsk`) — bez `LMJPID<id>sk`.
  - Nové fyzické WebSocket spojenie vzniká pri otvorení novej karty alebo plnom reloade dokumentu, nie samostatne pre každý namespace.
- **[reálne] Natívny protokol LIVE detailu (`LMJPID<id>sk` + REST `/patches`)** (`assets/LIVE-report.json`, zistenie 47):
  - Transport je **Engine.IO v4 / Socket.IO** (`transport=websocket`, handshake `pingInterval = 25000 ms`, `pingTimeout = 20000 ms`).
  - Úvodná REST snímka `GET /rest/offer/v3/live/matches/{id}/patches?withEventTables=true…` vracia `matchPatches.patches[{version, value|patch}]` (v zázname zápas `8748400`, verzia `93`, 39 tabuliek, 126 boxov, 255 ocenených buniek).
  - Na otvorenej detailovej karte prichádzajú cez WebSocket rámce `42/LMJPID8748400sk,["LM",{"patch":[…],"version":N}]` so súvislými verziami **94…105** (12 rámcov po úvodnom reloade, spolu 2581 JSON-Patch operácií `add`/`replace`/`remove` za ~206 s, teda ~17,2 s medzi `LM` a ~215 operácií na jeden `LM`).
- **[reálne] Rozlíšenie `chrome.debugger.onDetach` vs. fyzického zatvorenia karty** (`docs/tipsport-observations.md`, zistenie 11):
  - Udalosť `detached` s dôvodom `ladenie ukončené (target_closed)` môže nastať aj na ďalej žijúcej karte (v zistení 11 sa rozšírenie k tej istej karte znova pripojilo o 1,3 s), preto ju nemožno považovať za dôkaz zatvorenia karty; skutočné zatvorenie karty emituje `chrome.tabs.onRemoved` s dôvodom `"karta zatvorená"` (resp. marker `live_detail_closed` / `pm_detail_closed`).
- **[reálne] Nikdy nezachytené v reálnych záznamoch**:
  - Natívny prichádzajúci rámec `UO` (napriek potvrdenému `40/MID<id>sk,` a `JOIN_ROOM ODDS`).
  - Viac než 2 `LMJPID<id>sk` namespaces súčasne na jednom fyzickom sockete (2 súbežné sú doložené, zistenie 49).
  - Priame prepnutie `ONLY_ONE` v detaile (`41/A` → REST `/patches` B → `40/B` → `pushState`) bez medzikroku prehľadu.
  - Serverom iniciované `41/<ns>,` pre `LMJPID<id>sk` alebo `MID<id>sk`.
  - Serverové limity na počet súčasne prihlásených `LMJPID<id>sk` / `MID<id>sk` namespaces alebo rýchlosť REST kontrol.

### Výsledky offline lifecycle analyzátora (`surebet/tipsport_feed/lifecycle.py`) nad reálnymi archívmi

Analyzátor bol spustený iba na čítanie nad existujúcimi archívmi (`python -m surebet.tipsport_feed.lifecycle --record "assets/LIVE-report.json" --match 8748400` a `--record "assets/report (2).json" --match 8301716`):

| Archív | Zápas (`match_id`) | Karta (`tab_id`) | Cieľový socket | `transition.kind` | `detach_reason` | `capture.complete` (`tail_auditable`) | `capture.reasons` | `phases.before.lm` | `verdict.namespace` | `verdict.socket` |
|---|---:|---:|---|---|---|---|---|---|---|
| `assets/LIVE-report.json` | `8748400` | `53244298` | `36637.1081` | `TAB_CLOSED` | `karta zatvorená` | `True` (`False`) | `['TAIL_NOT_AUDITABLE']` (`seq_gaps=[]`, `last_measure_at=1794204262.706`) | `13` (`93..105`, `contiguous=True`) | `SOCKET_GONE` | `TAB_CLOSED` |
| `assets/report (2).json` | `8301716` | `53244271` | `59034.641` | `TAB_CLOSED` | `karta zatvorená` | `True` (`False`) | `['TAIL_NOT_AUDITABLE']` (`seq_gaps=[]`, `last_measure_at=1794166752.281`) | `0` (`None..None`, `contiguous=True`) | `SOCKET_GONE` | `TAB_CLOSED` |

- V oboch reálnych archívoch bola detailová karta ukončená fyzickým zatvorením (`transition.kind = "TAB_CLOSED"`, `detach_reason = "karta zatvorená"`).
- `phases.before.lm = 13 (93..105)` v `LIVE-report.json` zahŕňa aj `LM` verzie `93` prijatý pred úvodným reloadom karty (`page_load` na LIVE kanáli, `seq 48`); po reloade nadväzuje na REST snímku `93` presne 12 rámcov `94…105` z odseku vyššie. Archív má spolu 15 riadkov `ws_test` `LM` pre `8748400`: ďalšie dva (`143`, `144`) patria samostatnej neskoršej kontrolnej karte `53244302`, nie analyzovanej detailovej karte `53244298`. Čísla 12, 13 a 15 sú teda správne, len pokrývajú iné okno.
- Meracia postupnosť `seq` bola od `measure_start` pred otvorením cieľového socketu až po poslednú zaznamenanú správu bez medzier (`seq 1..114` v `LIVE-report.json`, `seq 1..37` v `report (2).json`), pričom pred zatvorením karty nebolo zachytené žiadne odchádzajúce `41/LMJPID<id>sk,`.
- Keďže prípadné neodoslané meracie správy tesne pred zatvorením karty nemajú neskoršiu `seq`, ktorá by ich stratu odhalila, analyzátor pri `TAB_CLOSED` vždy nastavuje `tail_auditable = False` a informatívny dôvod `TAIL_NOT_AUDITABLE` s časom poslednej meracej správy `last_measure_at`.

### Produkčný klientsky kód (`assets/tezt`, zistenie 48) — statický dôkaz, nie wire záznam

- **[reálne, bundle]** `SocketIoService` (záznam 111 `2e2ut7h7u5gzz.js`) vytvára na kartu jediný `Manager` (`transports: ["websocket"]`, `withCredentials: true`); explicitná voľba `multiplex` v kóde nie je, namespaces vznikajú cez `socket("/" + prefix + suffix)` z tej istej inštancie. `deactivateSocketIo` volá iba `disconnect()` a `removeAllListeners()` daného namespace, `Manager` sa zatvára len pri skončení session.
- **[reálne, bundle]** `LMJPID<id>sk` aktivuje iba `LiveDetailStore` (záznam 72 `1kp8t979gl8j9.js`). Pri bežnom prechode `ONLY_ONE` je poradie: `deactivateSocketIo_(A)` (`41/LMJPID<A>sk,`) → REST `GET /rest/offer/v3/live/matches/<B>/patches` → `activateSocketIo_(B)` (`40/LMJPID<B>sk,`, URL je ešte A) → `history.pushState(B)`. Očakávaný výsledok analyzátora je `overlap=False` (`TARGET_END_BEFORE_PEER_REQUEST`) a medzera počas REST pre B.
- **[reálne, bundle]** Multiview `ADD_RIGHT`/`ADD_LEFT` pri jednom zobrazenom zápase pridá B bez `deactivateSocketIo_(A)`; strop sú 2 zápasy, hash `#matches=A,B`, podmienka `document.body.clientWidth >= 1344` sa vyhodnocuje v JS. Odchod do prehľadu robí `LIVE_DESTROY_MULTIVIEW` (odpojí všetky). Iná natívna cesta k viac než 2 súbežným `LMJPID` v jednej karte v bundli nie je.
- `F_MATCH<id>` pripája a odpája widget fórových komentárov (`useForumSockets`, záznam 117), nie `LiveDetailStore`; jeho poradie voči `LMJPID` sa z bundlu neodvodzuje.

### Živé wire záznamy z bežného Chrome: odchod A → prehľad → B a multiview A + B (zistenie 49, 2026-11-10)

Dva ručné behy používateľa, rozšírenie bez zmeny. Hodnoty sú nezávisle prepočítané z `ns_seen`, `ws_test` a `heartbeat.measure.ns`; záznamy sú súkromne archivované v `assets/verified-experiments/2026-11-10/lifecycle/`.

| Beh | Karta | A / B | Cesta karty | Fyzický socket | `41/LMJPID<A>sk,` | `40/LMJPID<B>sk,` (ACK) | `LM` pre A po ACK B | `LM` pre B | `overlap` (`overlap_basis`) | `gap_s` / `overlap_s` |
|---|---:|---|---|---|---|---|---:|---|---|---|
| 1 – odchod cez prehľad | `53244416` | `8756663` / `8753711` | detail A → `/live/esporty-188` (`7.444 s`) → detail B | `24729.893` (jediný, bez `close`) | `+0.098 s` po zmene cesty na prehľad | `+0.118 s` po zmene cesty na B (`+0.050 s`) | `0` | `18` (telá `17`, verzie `44..60`) | `False` (`TARGET_END_BEFORE_PEER_REQUEST`) | `gap_s = 7.464 s` |
| 2 – multiview | `53244418` | `8752799` / `8754793` | detail A, cesta bez zmeny | `28122.749` (jediný, bez `close`) | nikdy | `51.3 s` po ACK A (`+0.118 s`) | `28` (verzie `620..647`) | `11` (bez tiel) | `True` (`TARGET_LM_AFTER_PEER_ACK`) | `overlap_s ≥ 161.406 s` |

- **[reálne]** Fyzické spojenie prežilo odchod z detailu do prehľadu aj otvorenie ďalšieho detailu. Klient pri odchode odoslal `41/LMJPID<A>sk,` (server neodpovedal `41`) a do zatvorenia karty (135,7 s) už pre A neprišiel žiadny `LM`; predtým prichádzal priemerne každých 3,5 s. Zachytená vetva zodpovedá odchodu z detailu (`LIVE_DESTROY_MULTIVIEW`), nie priamemu `ONLY_ONE`. REST `/patches` pre B rozšírenie nezachytilo, takže poradie REST B voči `40/B` drôt nedokladá.
- **[reálne]** V multiview server na jednom spojení súčasne zásoboval 2 `LMJPID`: A dostal 28 `LM` (verzie bez medzery) až do 161,183 s po ACK B a B 11 `LM` medzi 1,9–36,3 s a 147,2 s po svojom ACK. `41/A` neodišlo nikdy. Hash `#matches=` v zázname nie je (rozšírenie ukladá iba `pathname`); multiview dokladá druhý `LMJPID` bez zmeny cesty a bez odhlásenia A, čo je podľa bundlu jediná natívna vetva.
- Analyzátor nad celým súborom behu 2 zvolil za prechod zrušenie sledovania v popupe pred prvým `40/A` a dal fail-closed `UNKNOWN` / `overlap=None` (`SOCKET_UNKNOWN`). Hodnoty v tabuľke sú z úseku od opätovného zapnutia sledovania (`seq` od 1, 728 zo 745 záznamov), analyzátor bez zmeny kódu: `TAB_CLOSED`, `capture.complete=True` (`TAIL_NOT_AUDITABLE`).
- `F_MATCH<id>` (fórum) sa opakovane odhlasuje a hneď znova prihlasuje a fórum A ostalo pripojené aj po odchode na B. Kurzy neprenáša, pre správcu odberov nie je signálom.

---

## 2. Iba lokálny mock (syntetické dáta, nedokazuje správanie Tipsportu)

### MOCK: Funkčný benchmark s injektovaním chýb (`--profile functional`)

Beh `python -m surebet.tipsport_feed.sub_bench --profile functional --json /tmp/sub-functional.json` (8 LIVE + 2 PRE-MATCH odbery na 1 fyzickom spojení, 40 s okno, `lm_interval = 1 s`, `ops_per_lm = 20`, `audit_every_s = 3 s`, `probe_after_s = 3 s`, `max_age_s = 6 s`):

| Metrika | Hodnota |
|---|---:|
| `physical_connections` / `mock_clients` | `1` / `1` |
| `namespaces_connected` / `rooms` | `10` / `2` |
| `threads` | `7` |
| `time_to_all_current_s` | `0.282 s` |
| `lm_created` / `lm_applied` / `delivery_ratio` | `320` / `306` / `0.9563` |
| `clean.cpu_pct` / `clean.cpu_ms_per_lm` | `4.122 %` / `5.195 ms` |
| `clean.latency_ms (p50 / p95 / p99 / max)` | `0.2 / 0.235 / 0.251 / 0.251 ms` |
| `rss_baseline_mb` / `rss_max_mb` / `rss_delta_mb` | `39.859 MB` / `48.016 MB` / `8.157 MB` (`835.3 KB/odber`) |
| `rest_requests` (`baseline` / `stale_probe` / `probe` / `audit`) | `20` / `0` / `0` / `97` (`rest_queue_max = 9`) |
| `resumes` / `resyncs` / `probes` / `audits` | `6` / `20` / `0` / `100` |
| `stale_fraction` / `false_current_samples` | `0.028874` / `0` |
| `unattributed_episodes` / `cascade_episodes` | `0` / `0` |
| `converged` | `True` |

`audits` (`100`) počíta audity naplánované v `MatchSubscription.due()`, `rest_requests.audit` (`97`) iba skutočne odoslané REST požiadavky: `_RestQueue` drží na zápas jedinú úlohu (prioritnejšia ju nahradí, a ak `push` vráti `False`, supervisor kontrolu zruší cez `cancel_check()`) a worker check zahodí, ak odber pred odoslaním nie je `CURRENT` ani `STALE DATA_AGE`. `detect_ms`/`recovery_ms` sa merajú monotónnymi hodinami v procese benchmarku; `mute` porovnáva čas vytvorenia verzie v mocku s časom epizódy na stenových hodinách (dva procesy). Hodnoty sa neorezávajú, prípadná záporná detekcia by ostala viditeľná. Detekcia `diverge` závisí od fázy auditu (`audit_every_s = 3 s`) a čakania na verziu z REST: v troch behoch toho istého profilu vyšla `3132.711 ms`, `5287.477 ms` a `1062.83 ms`. Tabuľky sú z posledného behu nad finálnym kódom (`/tmp/sub-functional.json`).

### MOCK: Odozva na injektované chyby v `--profile functional`

| Chyba | Čas `t` (s) | Zasiahnuté LIVE odbery | Prvý dôvod `STALE` | `detect_ms.max` | `recovery_ms.max` | Obnovené |
|---|---:|---:|---|---:|---:|---|
| `drop` (`L1`) | `4.0` | `1` | `{'VERSION_GAP': 1}` | `1723.818 ms` | `56.725 ms` | `True` |
| `corrupt` (`L2`) | `7.0` | `1` | `{'PATCH_FAILED': 1}` | `224.494 ms` | `56.927 ms` | `True` |
| `ns-drop` (`L3`) | `10.0` | `1` | `{'NAMESPACE_LOST': 1}` | `2.239 ms` | `1332.894 ms` | `True` |
| `mute` (`L4`) | `13.0` | `1` | `{'SUBSCRIPTION_SILENT': 1}` | `2526.371 ms` | `60.047 ms` | `True` |
| `kill` (všetky) | `18.0` | `8` | `{'SOCKET_LOST': 8}` | `1.834 ms` | `1255.29 ms` (p50 `748.769 ms`) | `True` |
| `rest-delay+drop` (`L5`, REST `0.8 s`) | `24.0` | `1` | `{'VERSION_GAP': 1}` | `1714.072 ms` | `901.85 ms` | `True` |
| `diverge` (`L6`) | `27.0` | `1` | `{'CONTENT_MISMATCH': 1}` | `1062.83 ms` | `830.687 ms` | `True` |

### MOCK: Škálovanie na 1 fyzickom spojení (`--profile scale`, 10 / 100 / 1000 LIVE odberov)

Tenisový profil podľa zistenia 47 (`lm_interval = 17 s`, `ops_per_lm = 215`, 40 tabuliek × 6 buniek = 240 príležitostí na zápas, 60 s čisté okno) + záťažový beh pre 100 zápasov (`lm_interval = 1 s`, `ops_per_lm = 20`, teda `100 LM/s`):

| Beh (`scale`) | `live` | `rest_rate` (req/s) | `physical_connections` | `threads` | `time_to_all_current_s` | `lm_created` / `lm_applied` | `delivery_ratio` | `clean.cpu_pct` | `clean.cpu_ms_per_lm` | `clean.latency_ms` (p50 / p95 / p99 / max) | `rss_max_mb` (`rss_delta_mb`) | `rss_per_sub_kb` | `rest_queue_max` | `rest_wait_ms` (p50 / p95 / max) | `converged` |
|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---|---|---|---|---|---|
| `scale --live 10` | `10` | `10` | `1` | `7` | `1.001 s` | `34 / 34` | `1.0` | `0.490 %` | `8.6513 ms` | `0.214 / 0.270 / 0.660 / 0.660 ms` | `47.312 MB` (`7.562 MB`) | `774.3 KB` | `6` | `427.3 / 956.1 / 956.1 ms` | `True` |
| `scale --live 100` | `100` | `10` | `1` | `7` | `10.503 s` | `353 / 353` | `1.0` | `3.151 %` | `5.3589 ms` | `0.235 / 2.135 / 4.050 / 4.947 ms` | `67.094 MB` (`27.282 MB`) | `279.4 KB` | `96` | `5289.8 / 9934.2 / 10458.0 ms` | `True` |
| `scale --live 100` (záťaž `1 s / 20 op.`) | `100` | `10` | `1` | `7` | `10.469 s` | `6000 / 6000` | `1.0` | `28.319 %` | `2.8334 ms` | `0.237 / 8.858 / 18.341 / 30.121 ms` | `70.828 MB` (`31.016 MB`) | `317.6 KB` | `96` | `5271.9 / 9873.5 / 10404.5 ms` | `True` |
| `scale --live 1000` | `1000` | `10` | `1` | `7` | `105.398 s` | `3521 / 3521` | `1.0` | `25.422 %` | `4.3382 ms` | `0.223 / 5.277 / 18.996 / 92.176 ms` | `295.531 MB` (`254.734 MB`) | `260.8 KB` | `995` | `52700.4 / 100043.2 / 105347.3 ms` | `True` |
| `scale --live 1000 --rest-rate 50` | `1000` | `50` | `1` | `7` | `25.859 s` | `3508 / 3508` | `1.0` | `25.121 %` | `4.2992 ms` | `0.229 / 5.032 / 7.536 / 84.308 ms` | `268.266 MB` (`227.657 MB`) | `233.1 KB` | `995` | `12825.0 / 24496.7 / 25806.2 ms` | `True` |

- Pri `1000` súčasných LIVE odberoch je čas do plnej aktuálnosti (`time_to_all_current_s`) priamo určený nastaveným stropom `RateLimiter` (`rest_rate_per_s`): pri predvolených `10 req/s` trvá počiatočné stiahnutie 1000 REST snímok `105,398 s` (`rest_queue_max = 995`, `rest_wait_ms.p95 = 100043,2 ms`), zatiaľ čo pri `50 req/s` klesne na `25,859 s` (`rest_wait_ms.p95 = 24496,7 ms`). Počas čakania na baseline sa prichádzajúce `LM` verzie ukladajú do `pending` bufferu a po príchode REST snímky sa súvisle prehrajú (`delivery_ratio = 1.0`).
- Všetky behy v tejto sekcii a v sekcii 3 sú nad finálnym kódom po revízii (vrátane odkladu `behind` kontrol); záväzné sú iba hodnoty v tabuľkách. CPU a latencia sa medzi opakovanými behmi toho istého profilu na tom istom stroji líšia rádovo o desiatky percent (napr. `compare` `single` `clean.cpu_pct` `13,0 %` v staršom, už neplatnom behu pred revíziou a `16,5 %` v tomto behu), preto sú vhodné na porovnanie rádov a pomeru `single`/`multi`, nie ako presné konštanty.

### MOCK: Chrome E2E experiment životného cyklu (`surebet/tipsport_feed/e2e_lifecycle.py` proti localhost `devmock`)

Beh `python -m surebet.tipsport_feed.e2e_lifecycle` (Chrome for Testing so skutočným nezmeneným rozšírením `0.4.2` proti `devmock.py`):

| Scenár (`devmock`) | Simulovaná akcia detailovej karty | `transition.kind` | `capture.complete` | `capture.reasons` | `phases.after.lm.count` | `verdict.namespace` | `verdict.socket` |
|---|---|---|---|---|---:|---|---|
| `after` | `history.pushState("/live")` + o 300 ms `41/LMJPID…` a `41/F_MATCH…` | `PATH_CHANGE` | `True` | `[]` | `0` | `DISCONNECT_SENT` | `SAME_SOCKET_ALIVE` |
| `none` | `history.pushState("/live")` bez odoslania `41` | `PATH_CHANGE` | `True` | `[]` | `2` | `STILL_DELIVERING` | `SAME_SOCKET_ALIVE` |
| `before` | `41/LMJPID…` a `41/F_MATCH…` synchrónne pred `history.pushState("/live")` | `PATH_CHANGE` | `True` | `[]` | `0` | `DISCONNECT_SENT` | `SAME_SOCKET_ALIVE` |
| `match_b` | `41/LMJPID<A>` a `41/F_MATCH<A>`, po 120 ms `40/LMJPID<B>` a `40/F_MATCH<B>` na tom istom sockete, potom `history.pushState(B)` | `PATH_CHANGE` | `True` | `[]` | `0` | `DISCONNECT_SENT` | `SAME_SOCKET_ALIVE` |
| `close` | Fyzické zatvorenie karty `close_tab` bez `41` | `TAB_CLOSED` | `True` (`tail_auditable=False`) | `['TAIL_NOT_AUDITABLE']` | `0` | `SOCKET_GONE` | `TAB_CLOSED` |

- V scenári `before` v tomto behu CDP doručilo odchádzajúce `41` rámce ešte pred prepnutím generácie v `startGeneration`, takže výsledkom bolo `DISCONNECT_SENT` (`complete = True`). Ak v inom behu alebo na reálnej stránke `startGeneration` pri SPA zahodí ešte neodoslanú meraciu frontu starej generácie, analyzátor deteguje `MEASUREMENT_SEQUENCE_GAP` a vráti konzervatívne `UNKNOWN` (nikdy falošné potvrdenie neprítomnosti).
- V scenári `match_b` analyzátor vyhodnotil B v `peer_matches`: `same_socket_as_target=True`, `overlap=False` (`TARGET_END_BEFORE_PEER_REQUEST`), `gap_s=0.133`, `lm_count=2` (z `heartbeat.measure.ns`, B nebol testovací zápas), `target_lm_after_peer_ack=0`. Poradie napodobňuje bundle pri `ONLY_ONE`; je to dôkaz analyzátora a rozšírenia proti mocku, nie správania Tipsportu.

---

## 3. MOCK: 1 fyzické spojenie × 100 namespaces vs. 100 fyzických spojení

Beh `python -m surebet.tipsport_feed.sub_bench --profile compare --json /tmp/sub-compare.json` (`100` LIVE zápasov, `duration = 150 s`, `clean = 30 s`, `lm_interval = 2 s`, `ops_per_lm = 50`, `rest_rate = 10 req/s`, dva samostatné podprocesy pre `single` (`--max-ns-per-conn 0`) a `multi` (`--max-ns-per-conn 1`)):

| Metrika | `single` (1 WS × 100 ns) | `multi` (100 WS × 1 ns) |
|---|---:|---:|
| `physical_connections` | `1` | `100` |
| `threads` | `7` | `106` |
| `time_to_all_current_s` | `10.494 s` | `10.530 s` |
| `clean.cpu_pct` | `16.461 %` | `17.622 %` |
| `clean.cpu_ms_per_lm` | `3.3035 ms` | `3.5245 ms` |
| `rss_max_mb` | `78.828 MB` | `83.078 MB` |
| `rss_delta_mb` | `38.812 MB` | `42.984 MB` |
| `rss_per_sub_kb` | `397.435 KB` | `440.156 KB` |
| `clean.latency_ms.p50` | `0.208 ms` | `0.186 ms` |
| `clean.latency_ms.p95` | `6.235 ms` | `6.662 ms` |
| `clean.latency_ms.p99` | `12.754 ms` | `12.934 ms` |
| `delivery_ratio` | `0.9824` | `0.9873` |
| `stale_fraction` | `0.026759` | `0.015358` |
| `false_current_samples` | `0` | `0` |
| `resumes` | `152` | `70` |
| `resyncs` | `154` | `137` |
| `sum(rest_requests)` | `155` | `138` |
| `rest_queue_max` | `100` | `100` |
| `rest_wait_ms.p95` | `9641.358 ms` | `9622.801 ms` |
| `converged` | `True` | `True` |
| `fault:kill?count=1.affected` (`t = 30 s`) | `100` | `1` |
| `fault:kill?count=1.recovery_ms.max` | `4777.119 ms` | `2570.981 ms` |
| `fault:drop.affected` (`t = 50 s`, L1–L5) | `5` | `5` |
| `fault:drop.recovery_ms.max` | `217.621 ms` | `110.034 ms` |
| `fault:mute.affected` (`t = 60 s`, L6) | `1` | `1` |
| `fault:mute.recovery_ms.max` | `106.507 ms` | `110.032 ms` |
| `fault:kill.affected` (`t = 100 s`, všetky) | `100` | `100` |
| `fault:kill.recovery_ms.max` | `5292.876 ms` | `5645.998 ms` |

### Interpretácia porovnania (`single` vs. `multi`)

1. **Blast radius jednotlivého spojenia (`kill?count=1`):** Pri multiplexovaní všetkých 100 namespaces na jedno spojenie (`single`) výpadok jediného TCP/WebSocket spojenia okamžite zneplatní všetkých `100` odberov naraz, zatiaľ čo pri `multi` (100 spojení) zasiahne iba `1` zápas a zvyšných 99 zostáva bez prerušenia `CURRENT`. `stale_fraction` (`0,0268` vs. `0,0154`) je podiel za celý beh vrátane štartu a všetkých chýb v ňom, nie iba za túto jednu udalosť.
2. **Búrka reconnectov a celkový výpadok (`kill` všetkých v `t = 100 s`):** Pri súčasnom zhodení všetkých spojení musí `multi` znovu otvoriť a vykonať Engine.IO handshake na 100 TCP socketoch paralelne. Maximálna obnova bola `5646,0 ms` oproti `5292,9 ms` pri jedinom spojení (`single`), teda približne o 7 % dlhšia; starší, už neplatný beh pred revíziou mal `6896,0` vs. `5771,3 ms`. Smer je rovnaký, veľkosť rozdielu medzi behmi kolíše a pri 100 spojeniach na localhoste nie je výrazná.
3. **Správanie REST fronty a bez-REST `resume`:** Po výpadku spojenia (`SOCKET_LOST`) sa zápasy, ktorým po opätovnom `40/LMJPID…` príde bezprostredne nasledujúca verzia `version + 1`, obnovia priamo cez `resume` bez REST volania (a prípadná čakajúca `baseline` úloha sa z `_RestQueue` pri prechode do `CURRENT` preskočí); REST resync potrebovali iba tie odbery, ktorým počas výpadku spojenia ušla verzia.
4. **Režijné náklady vlákien, deskriptorov a pingov:** Režim `single` vystačí so `7` vláknami (1 slot + 4 REST workery + supervisor + hlavné vlákno) a 1 ping/pong slučkou (`78,83 MB` RSS), kým `multi` drží `106` vlákien (100 slotových vlákien, z ktorých každé číta svoj WebSocket a samo odpovedá na Engine.IO ping `2` pongom `3`, plus 4 REST workery, supervisor a hlavné vlákno; `83,08 MB` RSS) a na reálnom serveri by znamenal 100× vyšší počet súbežných TCP/TLS spojení z jednej IP adresy.
5. **Čo lokálny mock nemeria:** Lokálny benchmark nemeria serverové limity a férovosť plánovania Tipsportu (či server pri stovkách `LMJPID` na jednom sockete nedegraduje alebo neodmieta odbery), head-of-line blokovanie TCP pri reálnej strate paketov na internete, TLS handshake réžiu ani skutočné rate-limity (HTTP 403/429) pri hromadnom REST resyncu.

---

## 4. Čo treba overiť na skutočnom Tipsporte

Nič z tohto zoznamu nie je overené lokálnym mockom ani statickým bundlom; každý bod čaká na skutočný dôkaz.

1. **Priame prepnutie `ONLY_ONE` v detaile:** bundle (sekcia 1) určuje poradie `41/A` → REST `/patches` B → `40/B` → `pushState`. Na drôte je zatiaľ doložený iba odchod z detailu cez prehľad na B a multiview A + B (zistenie 49). Pri opakovaní behu 1 treba B otvoriť priamo z detailu A, bez medzikroku `/live/<šport>`; postup je v `surebet/tipsport_feed/README.md`, sekcia „Experiment: Prechod zo zápasu A na zápas B v tej istej karte a natívny multiview A + B“.
2. **Viac než 2 `LMJPID` na jednom fyzickom spojení:** natívne UI má strop 2 (multiview) a 2 súbežné `LMJPID` na jednom spojení sú doložené (zistenie 49). Správanie servera pri desiatkach až stovkách `LMJPID` na sockete (odmietnutie, degradácia, férovosť, limity 403/429 pre spojenia) sa natívnym klikaním vyvolať nedá; treba umelé odbery, ktoré dnes `SubscriptionManager` nemá.
3. **Autentifikácia a session WebSocketu mimo prehliadača:** holý Python klient neprejde ani s UA, `Origin`, `Referer` a cookie `__cf_bm` — Cloudflare vráti 403 (zistenie 50). Vlastné spojenie preto dnes vytvára mostík v kontexte karty (`bridge.py`) a cookies, `sid` ani tokeny do Pythonu nejdú.
4. **Prípustná rýchlosť REST kontrol:** pri 1000 odberoch a `audit_every_s = 300` vychádza ≈ 3,3 req/s plus `stale_probe` tichých odberov; úvodné baseline 1000 zápasov pri `10 req/s` trvá v mocku ≈ 104 s. Skutočné prahy 403/429 pre REST `/patches` sú neznáme.
5. **Detekcia tichého výpadku na reálnom serveri:** v zistení 47 prišiel `LM` približne každých 17 s, ale zápas bez pohybu kurzov je legitímne tichý. Prahy `probe_after_s` a `max_age_s` sú zatiaľ nastavené iba podľa mocku.
6. **Natívny tvar a kontinuita PRE-MATCH `UO`:** v reálnych záznamoch nebol zachytený žiadny `UO`. PRE-MATCH preto zostáva `TRANSPORT_ONLY`, `usable = False`.
7. **Loopback poistka `SubscriptionManager`:** proti Tipsportu ju zapína `allow_remote=True`, ktoré odovzdáva iba overená brána kapacitného rebríka; rebrík navyše vyžaduje mostík, inak produkciu fail-closed odmietne.
