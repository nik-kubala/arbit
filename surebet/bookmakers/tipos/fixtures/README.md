Zaznamenané odpovede stávkovky pre offline testy. Pred pridaním súboru spusti
`python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <súbor> --strict` – záznam nesmie
obsahovať cookies, tokeny, session ani osobné údaje. Ku každému súboru sem napíš, kedy a ako vznikol.

Súbory okrem `hub_stream.json.gz` vznikli 17. 11. 2026 o 14:06 SEČ priamo z `https://tipkurz.etipos.sk/WebServices` cez
`TiposClient` (`api.py`) nad `PoliteHTTP` s odstupom požiadaviek 1 s (44 požiadaviek PRE-MATCH, všetky
HTTP 200, bez cookies). Každý súbor je gzip (mtime 0) s JSON `{"t", "path", "body", "response"}`:
`t` = čas prijatia odpovede (unix s), `path` = endpoint, `body` = telo požiadavky **bez** `Token`,
`response` = celá odpoveď servera s `Token: null`. Anonymný token relácie (`GetLiveInitData`) sa neukladá;
odpovede `GetLiveInitData` v záznamoch nie sú. `capture_summary.py --strict` na všetkých súboroch: nič
podobné prihlasovacím údajom.

| Súbor | Endpoint | Obsah |
|---|---|---|
| `categories.json.gz` | `GetWebStandardCategories` | katalóg: 32 športov + 6 propagačných skratiek (`IsVirtual`) |
| `probes.json.gz` | `GetWebStandardEvents` | zoznam 8 odpovedí `Top 1` bez `GameIds` (športy 28, 31, 2, 5, 54, 41, 43, 42) – `AvailableGames` športov |
| `events_<šport>.json.gz` | `GetWebStandardEvents` | prvých 20 zápasov športu (`Top 20, Skip 0`) so všetkými trhmi (`GameIds` = 334 typov zo všetkých športov); športy 28 futbal, 31 hokej, 2 tenis, 5 basketbal, 41 volejbal, 43 stolný tenis, 54 hádzaná, 42 šípky |
| `event_2968621.json.gz` | `GetWebStandardEventExt` | detail zápasu Slovan Bratislava – Banská Bystrica (109 trhov = `DetailCount`) |
| `live_1..3.json.gz` | `webapi/GetLiveEventsWL` | tri po sebe idúce LIVE odpovede s odstupom ~3 s (64/63/63 zápasov, 11 športov) |
| `hub_stream.json.gz` | `webapi/GetLiveEventsWL` + SignalR `livehub` | 17. 11. 2026 14:54:25–14:55:24 SEČ: LIVE zoznam (59 zápasov), 8 odoslaných volaní (`subscribeToLiveEventsCount`, 5× `subscribeToEventDetail` – futbal 3007974, hokej 3021842, tenis 3023135, basketbal 3025507, volejbal 2956538 –, odber PRE-MATCH 2969936 = `null`, `unsubscribeFromEventDetail`) a 41 prijatých rámcov (úplné `R`, 16× `eventDetailChanged`, `liveEventsCountChanged`, keepalive `{}` každých 10 s). Formát `{"list", "sent": [[t, json]], "frames": [[t, raw]]}`; anonymný token relácie v argumentoch volaní aj `G` (groups token) nahradený `null` |

Záznamy sú výrez (Top 20 na šport, 5 LIVE detailov), nie celá ponuka – celá PRE-MATCH ponuka má ~1 800 zápasov a ~40 MB.

Pri teste C4 `test_c4_fixture_flight_only_before_send` slúži detail 2968621 ako odpoveď pre súbežné overenia rôznych výberov. Zdieľa sa len čakajúci POST toho istého zápasu, nie už odoslaná požiadavka ani staré potvrdenie. `adapter.c4.joined` počíta pripojenia, nie úspechy. Adaptér kontroluje prijatý trh a jeho čas; `RefreshCoordinator` overuje každý natívny výber osobitne.
Čísla živého behu sú v `../COVERAGE.md`.
