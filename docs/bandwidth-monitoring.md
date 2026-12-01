# Prenos dát zberačov (Inspector → Kvalita zberu → Prenos dát)

Trvalé meranie, koľko dát sťahuje každý zberač zo stávkovky. Beží na serveri nepretržite
(Inspector zapisuje vzorku raz za minútu aj bez otvoreného prehliadača) a nevytvára žiadnu
požiadavku na stávkovku.

## Kde sa meria

Každá odpoveď sa počíta **práve raz**, v procese, ktorý ju prijal zo siete. Vnútorné kópie
(brána, export `/odds/v1`, Inspector) sa k prenosu zo stávkovky nepripočítavajú.

| Zberač | Metóda | Čo je presné | Čo chýba |
|---|---|---|---|
| Natívny HTTP (Fortuna, Tipos) | `socket-read`: `PoliteHTTP` obalí socket každej odpovede počítadlom (`_CountingReader` na `r.raw._fp.fp`) | bajty tiel zo socketu pred dekompresiou vrátane chunked rámcovania, hlavičky odpovede, presmerovania; overené bajt po bajte voči lokálnemu serveru | TLS/TCP réžia; neprečítané telá chybových odpovedí (len deklarovaná dĺžka `unread`); odoslané bajty sú rekonštrukcia požiadavky; timeouty a spadnuté spojenia sú `unmeasured` |
| Prehliadač (Nike, Synottip, Stake, Tipsport, Chance, DOXXbet, Bet365) | `cdp-network`: automat počúva udalosti Chrome DevTools Network vlastných kariet (`loadingFinished.encodedDataLength`, `dataReceived`, `loadingFailed`, WebSocket rámce) | hlavičky + telo pred dekompresiou tak, ako ich hlási Chrome; overené presnou zhodou s bajtmi zapísanými lokálnym serverom | TLS/QUIC réžia; service workery a iframe v samostatnom procese; WebSocket = veľkosť správ po permessage-deflate rozbalení + odhad hlavičky rámca; odoslané bajty sú odhad (~99 % v teste) |
| Interné automat → brána | počítadlo v `queue.mjs` | počet položiek, JSON bajty, podiel gzip POST tela | nie je to prenos zo stávkovky a nikdy sa k nemu nepripočítava |

Prehliadačové karty obsahujú aj vlastnú prevádzku stránky (JS, obrázky, analytika, jej vlastné
API volania). Delí sa na `api` (Fetch/XHR/EventSource), `page` (ostatné) a `ws`; prenos je súčet
všetkého, čo karta stiahla, lebo aj to ide zo siete.

Natívne WebSockety (Fortuna STOMP, Tipos SignalR) sú v produkcii vypnuté a nemerajú sa.
Prehliadačové značky pre hostiteľov vlastnené natívnym producentom (Fortuna, Tipos) brána
odmieta; v produkcii takú kartu automat nemá.

## Tok čítačov

```mermaid
flowchart LR
  N[PoliteHTTP traffic] --> F[ingest_status.json každých 30 s] --> O[OpsMonitor]
  C[CDP Network v automate] --> M["/__surebet_traffic každých 30 s"] --> G[brána /api/status] --> O
  O --> H[Hub._sample_ops raz za minútu] --> T[(collection-quality.sqlite traffic_*)] --> A["/api/bandwidth"] --> U[Prenos dát]
```

Čítače sú kumulatívne od štartu procesu zberača (`epoch`, `since`). Inspector ukladá iba
rozdiely medzi dvoma hláseniami:

- rovnaká epocha a rastúce čítače → rozdiel sa rozdelí na minúty podľa prekrytia;
- nová epocha (reštart zberača) → počíta sa od štartu nového procesu, interval dostane príznak
  `reset` (prenos starého procesu po jeho poslednom hlásení chýba);
- hlásenie bez posunu času, staršie ako 180 s alebo z budúcnosti → žiadny riadok (medzera, nie nula);
- medzera medzi hláseniami nad 300 s → objem sa rozloží a dostane príznak `spread`;
- posledné čítače sa ukladajú do `traffic_src`, takže reštart Inspectora ani nasadenie nič nestratí.

Zastavený (napr. Tipos `ACCESS-STOP`) alebo pozastavený zberač, ktorý ďalej hlási nulový rozdiel,
má riadky so stavom `stopped`/`paused`; graf ich kreslí prerušovanou čiarou.

## Úložisko a API

- Súbor `collection-quality.sqlite` v `--history-dir` (ten istý ako história kvality).
- `traffic_min`: minútové riadky, 2 dni. `traffic_q`: 15-minútové riadky, 35 dní. Jeden riadok na zdroj
  a interval, ~130 B. Pri 8 zdrojoch ≈ 3 MB + 3,5 MB. Mazanie raz za hodinu, zápis raz za minútu.
- Pri nedostatku miesta (`--min-free-mb`) sa vzorka nezapíše.
- `GET /api/bandwidth?range=1h|6h|24h|7d|30d` → zdroje, súčty po stávkovkách, časový rad
  (krok 1 min / 5 min / 15 min / 1 h / 3 h), aktuálna rýchlosť (posledných 5 min), začiatok merania,
  pokrytie výbermi z Kvality zberu, réžia zápisu poslednej vzorky (`cost.cpu_ms` = CPU vlákna,
  `cost.ms` = trvanie vrátane čakania na disk a GIL).

## Čo UI ukazuje

- Prepínač **Sieť** (`rx + ws_rx`, bajty zo siete) / **Dekomprimované** (`body`, telá po rozbalení,
  výslovne označené ako nie sieťový prenos). Metódy sa nesčítavajú bez označenia.
- Medzera = bez hlásenia; prerušovaná čiara = zberač zastavený/pozastavený; prázdny bod = neúplný
  interval (reštart, rozloženie, čiastočné meranie, prebiehajúci interval); sivá plocha = pred
  začiatkom merania. História pred nasadením neexistuje a nedopočítava sa.
- Podrobnosti podľa zdroja (odoslané, zlyhané, neprečítané, WebSocket, stránka, interné) a endpointy
  od štartu procesu zberača.

## Overenie

- `surebet/ingestion/tests.py::test_http_traffic_counts_socket_bytes`: chunked gzip, POST,
  404 s neprečítaným telom, mŕtvy port; bajty sa rovnajú bajtom servera.
- `tools/bet365-cdp/test-traffic.mjs` (`CHROME_BIN=… node test-traffic.mjs`): reálny Chrome proti
  lokálnemu serveru, gzip, POST, 404, prerušená odpoveď, WebSocket, výmena karty.
- `surebet/cdp_gateway/tests.py::test_traffic_marker`, `surebet/inspector/tests_bandwidth.py`
  (rozdiely, reštarty, medzery, dvojité hlásenie, natívny súbor → `/api/bandwidth`).

## Overenie v produkcii (proxmox2, 1. 12. 2026)

Porovnanie s jadrovými TCP počítadlami (`ss -tinp`, `bytes_received`), 600 s, sokety vzorkované
každú sekundu vrátane tých, ktoré sa počas okna zatvorili (TCP bajty obsahujú TLS rámce, merače nie):

| Zdroj | Merač | Jadro TCP | Merač / jadro |
|---|---|---|---|
| Fortuna `socket-read` (8 soketov, 2 392 požiadaviek) | 11 830 010 B | 11 842 158 B | 0,999 |
| Prehliadač `cdp-network` (12 soketov, všetky karty) | 175 112 596 B | 167 392 751 B | 1,046 |

Natívny merač je presný na 0,1 % (rozdiel je TLS réžia). CDP merač prehliadača ukazuje približne
o 5 % viac než jadro; príčina nie je potvrdená (kandidáti: krátke spojenia medzi sekundovými
vzorkami jadra, účtovanie hlavičiek HTTP/2 v Chrome). UDP 443 (QUIC) sokety prehliadač nemal.

Synottip v produkcii: 728,8 MB tiel zo siete → 729,3 MB po rozbalení za hodinu, teda bez
kompresie HTTP (potvrdené meraním). Nike 14,3×, Stake 10,7×, Fortuna 14,3×.
