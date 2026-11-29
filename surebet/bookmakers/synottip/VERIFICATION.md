# Synottip – správa o overení integrácie

Dátum: 2026-11-24 · Adaptér: `surebet/bookmakers/synottip/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Synottip (sport.synottip.sk) – CDP prematch cesta na vetve `feat/remote-server-deployment`.
Vstupy: natívna vetva `feat/synottip-ingestion` (`mapping.py` celé, fixture
`prematch_ext_3925289` – Bodo Glimt – LASK Linz z HAR 17. 11. 2026, pravidlová časť testov) a
zberač `tools/bet365-cdp/tipos.mjs` (`SITES.synottip`, `TiposCollector`, `tiposLoop`
v `main.mjs` synottip standalone via `sites`). LIVE/Hub vetva sa nepreberá (pozri Prečo táto
stratégia v INTEGRATION.md).

## Spôsob objavovania

S pomocou používateľa (história ветve a HAR záznamy) – žiadny nový výskum voči reálnej stránke.
Žiadny síťový ruch do SynotTipu v tejto práci (offline).

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `venv/bin/python -m surebet.bookmakers.synottip.tests` | 3.11 (2026-11-26) | `Synottip adaptér: OK – 19 testov` |
| `python -m surebet.bookmakers.synottip.tests` (venv 3.14 v `review/other-scrapers`) | 3.14 (2026-11-27) | `Synottip adaptér: OK – 21 testov` – nové: `test_cdp_source_page_without_declared_count_never_removes` (stránka bez `UnpaginatedEventCount` dávku neuzatvára a nič neodstraňuje; explicitná 0 naopak odstráni) a `test_cdp_source_mixed_pass_needs_count_on_closing_page` (počet na prvej strane, kratšia uzatváracia stránka bez neho – nič sa neodstraňuje). Pred opravou oba padajú: dávka bez poľa 3 zmazala zápasy 102/103, ktoré v nej neboli; zmiešaná dávka zmazala 104. |
| `pageEvents`/`eventCount` (tipos.mjs) na **reálnych** záznamoch `tipos/fixtures/events_{28,31,2,41,54}` | node 22 + 3.14 | 20 zápasov v stránke Top 20 a deklarované počty 543/182/193/57/85 sedia s `api.walk`/`decode` na bajt – JS a Python sa zhodujú na postupe `Skip` (predtým overené len na syntetických bajtoch) |
| `venv/bin/python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026) |
| `venv314/bin/python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026) |
| `venv/bin/python -m surebet.ingestion evidence synottip` | 3.11 (2026-11-26) | 1 záznam, `100 (21)` trhov so sémantikou, 331 kurzov do arbitráže |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py synottip --inspector .` | 3.11 (2026-11-25, po stránkovaní) | `OK: surebet/bookmakers/synottip passes the integration gate`, návrat 0 |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_inspector.py synottip --inspector .` | 3.11 | OK |
| `node --check tools/bet365-cdp/tipos.mjs && node tools/bet365-cdp/test-tipos.mjs` | Node 22 (2026-11-25) | `tipos: všetky testy prešli ✅` (vrátane stránkovania SynotTipu a `pageEvents`) |
| `node tools/bet365-cdp/test-e2e-tipos.mjs` | Chrome for Testing 149 (2026-11-25) | `tipos e2e: prešlo ✅ (požiadaviek na stránku 11, z toho odmietnutých 3, načítaní stránky 2, trvanie 36 s)` – spustené z dočasnej kópie mimo repo (skript hľadá len linuxové cesty k Chrome), `SITES=tipos`: požiadavky Tiposu nezmenené (`Top 1000`, `Skip 0`, telo na server `{CategoryID}`) |
| `venv/bin/python -m surebet.cdp_gateway.e2e --sites synottip` | automat `tipos.mjs` (`SITES.synottip`, Chrome for Testing) → brána → Inspector → scanner, mock na localhost (2026-11-25, po stránkovaní) | `E2E OK – mock, brána aj zberače spolu fungujú (offline)`: 4 uploady (1 stránka na šport, záznam má 20 zápasov < Top 500), 80 zápasov, 39 684 výberov s cenou, Inspector `ingesting` (68 eligible), scanner 68 udalostí (12 bez účastníkov), 403 test `denied` |
| izolované demo (`README.md`) | 3.11 | návrat 0 – demo nepoužíva Synottip; nič neodoslalo |
| `node tools/bet365-cdp/test-tipos.mjs` (všetky `test-*.mjs` + `test.mjs`) | Node 22 (2026-11-29, `fix/synottip-session-401` 7e7c2c4e) | `tipos: všetky testy prešli ✅` – nové testy SynotTip 401: ojedinelá 401 overenej relácie sa preskočí (bez zákazu, bez načítania, tempo bez zmeny), úspech nuluje počítadlo, tretia 401 po sebe obnoví reláciu, odmietnutá obnovená relácia aj 6 obnov/h = terminálny stop, 403/407/429/challenge terminálne aj po ojedinelej 401; Tipos 401 ostáva terminálne |
| `venv/bin/python -m surebet.cdp_gateway.e2e --sites synottip` | mock (2026-11-29) | `E2E OK`, 403 test `denied`, `hits_after_denial` 0 |
| `python -m surebet.tests` | 3.11 (13948492) a 3.14 (7e7c2c4e), 2026-11-29 | `Všetky testy prešli ✅`; `surebet-release stage` na proxmox2 tiež `Všetky testy prešli ✅` |

## Produkčné overenie 29. 11. 2026 (HTTP 401, proxmox2)

Pasívny CDP pozorovateľ karty (druhý klient, `Network.enable`, bez vlastných požiadaviek; kľúče ani cookies sa
nezapisovali) a log automatu. Príčina a riešenie: INTEGRATION.md „HTTP 401 = ojedinelé odmietnutie“.

| Okno | Výsledok |
|---|---|
| 19:04:57–19:21:28 (pôvodný kód) | 864 požiadaviek bez chyby, potom jedna 401 → `auth_required` v bráne. Natívne `GetWebHomeData` (19:04:51) a `getServerTime` (19:06:03) dostali 401 s tým istým kľúčom; kľúč platil (natívne `Result` 1) ešte o 20:02–20:05, stránka sa medzitým nenačítala. |
| 20:16–20:54 (13948492: obnova pri každej 401) | obnova 20:17:32 → nový `GetLiveInitData` 200 `Result` 1 → zber pokračoval o 13 s; spolu 3 obnovy za 25 min a natívny `getServerTime` 401 2 z 55 → zbytočné načítania, limit 6/h by sa vyčerpal |
| 20:54–21:16 (7e7c2c4e) | 930 požiadaviek, 3 ojedinelé 401 (vždy 1/2, nikdy dve po sebe), 0 načítaní stránky, 0 zákazov; 401 z oboch backendov (`nsw` 1 aj 2). Inspector: 1 153 zápasov, 24 805 trhov, 51 781 výberov, 8 športov / 200 súťaží, 24 693 trhov s vekom < 30 s, 1 122 eligible; scanner sťahuje 1 122 zápasov Synottipu. Úspešnosť 99,3 %, 0,73 požiadavky/s pri strope 0,75 (uložený stav z 401 o 19:21). |

Neoverené naživo: terminálny stop po odmietnutej obnovenej relácii a po 6 obnovách/h (len offline testy).

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NESPLNENÉ | Natívna vetva skončila denied – prevádzka ide CDP cestou, nie natívne (INTEGRATION.md „Prečo táto stratégia“). |
| Browser-dependent prevádzková pripravenosť | OVERENÉ (PREMATCH) | Produkcia proxmox2 29. 11. 2026: automat → brána → Inspector → scanner (sekcia Produkčné overenie). |
| Offline implementačná správnosť | OVERENÉ | `tests.py` 21 testov (stránka bez deklarovaného počtu neuzatvára dávku, uzatváracia stránka musí počet niesť, recorded, classify, európsky handicap a jeho čiara, polčasové rodiny, kombinácie 44/484/485 s marginálmi, CDP accept/reject/plan/resync/orezanie skončených, stránkovaná dávka: skladanie stránok, dedup a novší capture, kratšia stránka, diera v `Skip`, strop strán, deklarovaný počet, E2E arbitrage a false look-alikes) + gate evidence + mock E2E. Stránky zoznamu v testoch sú SYNTETICKÉ (telo zápasu z reálneho záznamu, obal a počty vymyslené) – reálny stránkovaný zoznam v zázname nie je. |
| Reálny PREMATCH zber | OVERENÉ | Produkcia 29. 11. 2026: 8 športov, ~1 150 zápasov, ~24 800 trhov v zoznamoch s GameIds; detaily vypnuté (`synottip_details`). |
| Reálny LIVE zber | NESPLNENÉ | LIVE sa vedome nezbiera (`info.live=False`) – pre CDP cestu neponúkaný; natívny LIVE hub zostáva na vetve. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Len jeden historický detail (futbal, 194 trhov); skutočná veľkosť stránky zoznamu a počet zápasov športu naživo nie sú zmerané (COVERAGE.md). |
| Zostávajúce neoverené správanie | NEOVERENÉ | Živý automat (403/429/challenge/silent), úplnosť zoznamov a stránkovanie voči reálnemu serveru. Overenie: etapa 4 runbooku `docs/remote-server-deployment.md` so súhlasom. |

## Kompatibilita s inšpektorom kurzov

`check_inspector.py synottip --inspector W`: OK (kontrakt + inspector E2E) – PREMATCH zdroj
`prematch` s `ensure`-schválanými trhmi (h2h, totals, handicap, 1h), bez LIVE.
`check_integration.py synottip --inspector W` taktiež prechádza (contract + inspector E2E).

## Neoverené predpoklady

- Tempo bez blokovania stránkou nad 1 req/s – neoverené; kľúč z vlastnej prevádzky stránky je overený naživo (29. 11. 2026).
- Plné GameIds zoznamy štyroch športov postačujú pre spotrebný plán (hot/wanted) – overiť naživo.
- `UnpaginatedEventCount` je spoľahlivá horná hranica – overiť naživo.
- Stránkovanie: server vráti najviac `Top` zápasov a `Skip` posúva o doručené zápasy (tak to robí archív
  `synottip.js:278-302`); veľkosť stránky 500 a strop 6 strán nie sú zmerané. **Chýbajúci dôkaz**: jeden
  živý beh `GetWebStandardEvents {CategoryID: 28, From, To, Top: 500, Skip: 0, IncludeLiveCategories: false,
  GameIds}` + ten istý s `Skip: 500` v karte SynotTipu – porovnať počet zápasov v odpovediach s
  `UnpaginatedEventCount` a s počtom zápasov, ktorý vidí web. Ak stránky nedajú deklarovaný počet, zdroj
  hlási `complete=False` a nič neodstraňuje (fail closed) – to je zámer, nie chyba.
- `max_age = 360 s` postačuje pre interval zoznamov (~10 s) – časť, overiť frekvenciou potvrdení.

## Obmedzenia a zostávajúca práca

Integrácia nie je pripravená na ostrú prevádzku: živý zber neoverený. Offline sú zelené modulové testy
(15, vrátane stránkovanej dávky), celá sada na 3.11 aj 3.14 a mock E2E automat → brána → Inspector → scanner.
Stránkovanie zoznamu je implementované podľa archívu, ale jeho správanie voči reálnemu serveru (veľkosť
stránky, počet zápasov športu) je NEOVERENÉ – záznam obsahuje len jeden detail zápasu. Ďalší krok: etapa 4
runbooku so súhlasom (zmerať stránky zoznamu), potom prvé meranie `surebetctl status` / Inspector „Prevádzka“.
