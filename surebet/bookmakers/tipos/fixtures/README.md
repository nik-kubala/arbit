Zaznamenané odpovede stávkovky pre offline testy. Pred pridaním súboru spusti
`python .omp/skills/bookmaker-integration/scripts/capture_summary.py <súbor> --strict` – záznam nesmie
obsahovať cookies, tokeny, session ani osobné údaje. Ku každému súboru sem napíš, kedy a ako vznikol.

Všetky súbory vznikli 17. 11. 2026 o 14:06 SEČ priamo z `https://tipkurz.etipos.sk/WebServices` cez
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

Záznamy sú výrez (Top 20 na šport), nie celá ponuka – celá PRE-MATCH ponuka má ~1 800 zápasov a ~40 MB.
Čísla živého behu sú v `../COVERAGE.md`.
