# Repository Guidelines

## Project Overview

Python scanner arbitráží: získava kurzy, páruje zápasy medzi stávkovkami, počíta surebety a vklady, posiela Telegram upozornenia. Hlavné zdroje sú Bet365 a Tipsport CZ cez PulseScore a verejné kurzy Fortuna SK; ďalšie adaptéry sú voliteľné. Flask panel umožňuje ovládanie servera bez terminálu. S používateľmi komunikuj po slovensky, príkazy dávaj kompletné a po jednotlivých krokoch.

## Architecture & Data Flow

- `surebet/main.py`: zostaví providerov a notifikátor; `scan_once()` načíta kurzy, zavolá `matcher.merge_sources()`, potom `arbitrage.find_surebets()`, overí čerstvosť Bet365 a odošle alebo upraví upozornenia. Úspešné odoslania deduplikuje a zapisuje do histórie.
- `surebet/models.py`: dataclasses `Event`, `Quote`, `Leg`, `Surebet`. `Event.markets` má tvar `trh → výsledok → list[Quote]`, napr. `h2h → home`. `surebet/markets.py` zjednocuje významy a kľúče trhov.
- Scanner je synchronný s vláknami, nie `asyncio`: `BackgroundFeed`, `ThreadPoolExecutor`, samostatná live slučka a WebSocket rotátor. Providery poskytujú `fetch() -> list[Event]`; `Throttled` uchováva cache.
- `surebet/web.py` je samostatný Flask/Waitress proces. Číta stavové JSON súbory a ovláda scanner cez `systemctl`/`journalctl`; nezdieľa jeho pamäť. Na serveri služby `surebet` a `surebet-web` potrebujú rovnaký pracovný adresár.
- `state.json`/`live_state.json` sú snapshoty, `sent.json` deduplikácia, `surebets_history.jsonl` história a `live_research.jsonl` výskum. Sú to ignorované prevádzkové dáta, nie fixtures. Zachovaj atómové zápisy cez dočasný súbor a `os.replace`.
- Nové stávkovky idú cez `surebet/ingestion/` (návrh a dôvody: `docs/ingestion-architecture.md`): adaptér v `surebet/bookmakers/<kľúč>/` posiela dávky kontraktu `surebet-odds/1` (`contract.py`) → `OddsStore` stráži kontinuitu (medzera alebo ticho = zdroj nepoužiteľný) → `bridge.py` prevedie `Semantics` na kľúče `markets.py` a každé vyradenie spočíta s dôvodom → `IngestProvider.fetch()` dá scanneru bežné `Event`/`Quote`. Zapína sa cez `BOOKMAKERS=fortuna,tipos` (zoznam: `python -m surebet.ingestion list`); staršie zdroje tej istej identity sa vypnú podľa `INFO.replaces`. Zber v inom procese/stroji číta scanner cez `INGEST_REMOTE=<kľúč>=<url>` (`/odds/v1`).
- `Quote.expires` vyradí kurz v `arbitrage._fresh` vždy, aj pri vypnutom limite veku; `Quote.trace` nesie natívne ID (`zdroj|trh|výber`). `ingest_status.json` je prevádzkový stav zberu (pokrytie, dôvody vyradenia).

## Key Directories

- `surebet/`: aplikačný balík vrátane CLI, výpočtov, konfigurácie, panela a jednoduchého testovacieho modulu.
- `surebet/providers/`: prevod dát zdrojov do spoločných modelov; `live_ws.py` je live WebSocket, `live.py` REST záloha, `demo.py` offline ukážkové dáta.
- `surebet/ingestion/`: spoločný kontrakt, store, most do arbitráže, pokrytie, sieťový export a `transport/` (SockJS/STOMP, Socket.IO rámce, JSON Patch, slušný HTTP klient). Neobsahuje nič špecifické pre stávkovku.
- `surebet/bookmakers/<kľúč>/`: adaptér stávkovky (`INFO`, `mapping.py`, `adapter.build()`, `tests.py` s `recorded()`, `INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`). Vnútornosti Fortuny ostávajú v `surebet/fortuna*`, Tipsportu v `surebet/tipsport_feed`.
- `surebet/inspector/`: lokálny inšpektor kurzov (`docs/odds-inspector.md`): číta iba exporty `/odds/v1`; každá stávkovka má vlastnú dráhu (`hub.Lane`: `OddsStore` + `Tracker` + história v SQLite `history.py` v `inspector_history/`, vlastné vlákna na zdroj), SSE na stávkovku a vanilla JS v `static/` bez buildu, ručná arbitráž cez `Hub.export` (zjednotenie prúdov `resolve.py`) → `merge_sources` → `find_surebets(family=…)` len pre overené rodiny. Push od viacerých serverov: `fleet.py`/`ingest.py`/`producers.py` + publisher `surebet/ingestion/publish.py` (`docs/unified-odds-dashboard.md`); epoch/seq zostávajú natívne, dostupnosť producenta je samostatná vrstva, nikdy syntetické dávky; globálnu `BOOK_FAMILY` nemeň. Nič nezbiera a nevolá stávkovky; `devsource.py` dáva lokálne testovacie dáta (`--demo`, `--replay <kľúč>`). Frontend nesmie obsahovať logiku konkrétnej stávkovky; jedna stávkovka nesmie zdieľať históriu ani kurzor s inou.
- `surebet/cdp_gateway/`: CDP brána (`python -m surebet.cdp_gateway serve`, 8780) namiesto panelového `/api/ingest` pre Node automat `tools/bet365-cdp`; smeruje odpovede podľa hostiteľa do `surebet/bookmakers/<kľúč>/cdp_source.py`, drží trvalé stavy stránok (`sites.json`: denied/rate_limited/auth_required/challenge) a exportuje `/odds/v1`. Stav sa po odmietnutí nikdy neobnoví sám.
- `deploy/`, `surebet/server/`: Linux server (`docs/remote-server-deployment.md`): `install.sh`, `surebet-release` (verzie + rollback), `surebetctl` (zdroje), systemd jednotky `surebet-server-*`, monitor CPU/RAM. Súvisiace vetvy `feat/remote-server-*`; na server nasadzuje iba používateľ.
- `.omp/skills/bookmaker-integration/`: postup integrácie ďalšej stávkovky (`/skill:bookmaker-integration <názov> <web> [záznamy]`), šablóny a kontrolné skripty.
- `.github/`: CI a šablóna pull requestov. Nepridávaj závislosť aplikácie od týchto súborov.

## Development Commands

Odporúčaný vývojový runtime: Python 3.11 alebo 3.14; použi `venv/` a pip. V koreni projektu vytvor prostredie cez `python3 -m venv venv`, aktivuj ho cez `source venv/bin/activate`, potom spusti `python -m pip install -r requirements.txt`.

| Účel | Príkaz v aktivovanom prostredí |
| --- | --- |
| Offline testy | `python -m surebet.tests` |
| Jednorazové demo | `python -m surebet.main --demo --once` – iba v izolovanom adresári, pozri nižšie |
| Jeden reálny prematch sken | `python -m surebet.main --once` |
| Jeden reálny live sken | `python -m surebet.main --live-once` |
| Trvalý scanner | `python -m surebet.main` |
| Panel s nastaveným heslom | `python -m surebet.web` |
| Analýza live výskumu | `python -m surebet.live_analysis` |
| Stav a pokrytie zberu adaptérov | `python -m surebet.ingestion status` (kód 1 pri probléme) |
| Prečo trh (ne)ide do arbitráže | `python -m surebet.ingestion explain <kľúč> <id zápasu>` |
| Pokrytie zo záznamov (tabuľky do COVERAGE.md) | `python -m surebet.ingestion evidence <kľúč>` |
| Kontrola integrácie stávkovky | `python .omp/skills/bookmaker-integration/scripts/check_integration.py <kľúč>` |
| Inšpektor kurzov (dashboard, :8790) | `python -m surebet.inspector [--export URL]` |
| Testovacie dáta pre inšpektor (:8771) | `python -m surebet.inspector.devsource --demo` |

Samostatný build ani nakonfigurovaný lint/formátovač neexistuje. `web_setup` vytvára Linux systemd službu panela; `preset server`/`preset mac` menia `.env`. Nie sú to bezpečné testovacie príkazy.

## Code Conventions & Common Patterns

- Zachovaj štýl okolia: 4 medzery, `snake_case` funkcie/premenné, `PascalCase` triedy, konštanty `UPPER_SNAKE_CASE`, typové anotácie a `from __future__ import annotations`. Texty pre používateľa a komentáre sú prevažne slovenské.
- Novú stávkovku pridávaj ako adaptér podľa skillu `bookmaker-integration`, nie ako ďalší provider: balík v `surebet/bookmakers/` sa zaregistruje sám (`ingestion/registry.py`), jeho testy spustí `python -m surebet.tests` bez úpravy. Adaptér zbiera všetky trhy; význam (`Semantics`) dostane len trh s dôkazom pravidiel vyhodnotenia, ostatné nesú `note`. Kľúče `markets.py` v balíku stávkovky neskladaj – vznikajú iba v `ingestion/semantics.py`. Existujúce providery (`main.build_providers()`) ostávajú pre staršie zdroje; závislosti odovzdávaj jednoducho a pri párovaní nemutuj vstupné eventy z cache.
- PulseScore: tempo bez limitu; používaj zdieľaný `RateLimiter` a `WSRotator`.
- Nové trhy pridávaj cez `markets.py` (gramatika kľúča) a `ingestion/semantics.py` (`SPORTS`); samostatne po kľúči sa počítajú iba čiary `.5`, celé a štvrtinové čiary iba v konzervatívnom páre čiar `arbitrage._line_pairs` alebo pokrytí osi `arbitrage._axis_covers` (vrátenie/polovičná výhra = nulová výplata). Intervalové trhy (`range`, `margin`) nesú výsledky `lo:hi`, kombinované trhy `x:` iba logicky možné výsledky (`markets.combo_outcomes`). Pravidlá konkrétnych stávkoviek (herné plány Fortuna/Tipos, výnimky Bet365, `REFERENCE_ONLY_BOOKS`) patria do `settlement_rules.py` ako úzke výnimky. Over zhodný význam u všetkých zdrojov: 90 min vs. predĺženie, poradie výsledkov, znamienko handicapu a prehodenie strán. Prispôsob parsery, výpočet, popisky a behaviorálne testy; podrobnosti v `docs/arbitrage-market-coverage.md`.
- `config.py` načítava `.env` pri importe; zmeny vyžadujú reštart procesu. Zápis nastavení rieši `envfile.py`; nové voľby panela patria aj do `web.py` `SETTINGS`/`SECRETS`.

## Important Files

- `requirements.txt`: spoločné runtime závislosti; bez lockfilu. `.env.example`: iba príklad, nie úplný zoznam; aktuálne voľby sú v `surebet/config.py`.
- `surebet/envfile.py`, `surebet/preset.py`, `surebet/web_setup.py`: nastavenia a serverový bootstrap. Setup vytvára len `surebet-web`; jednotka `surebet` už musí byť na serveri pripravená.
- `surebet/web.py` `UPDATE_ALLOWED_TOP`: aktualizácia zo ZIP/GitHubu zapisuje len povolené koreňové cesty a nemaže odstránené súbory. Nové runtime adresáre vyžadujú zmenu allowlistu. `.env` sa neprepisuje.
- `README.md`: lokálne spustenie, izolované demo a spolupráca. CI workflow pre PR a `main` je pripravený v samostatnom PR #1 (`chore/repository-setup`); na tejto vetve ani na skontrolovanom `origin/main` zatiaľ `.github/workflows/ci.yml` nie je. Neoznačuj lokálne testy za úspešné GitHub CI.

## Runtime/Tooling Preferences

Používaj Python moduly cez `python -m surebet.…`, pip a existujúci `requirements.txt`; nie Node/Bun ani nový balíčkovací systém. Produkčný panel používa Flask + Waitress, live zdroje `websocket-client`, HTTP `requests`; server vyžaduje Linux/systemd. Nikdy necommituj `.env`, API kľúče, tokeny, chat ID, heslá, `venv/` ani prevádzkové súbory.

Pracuj na krátkej vetve, napr. `fix/live-matching` alebo `feat/new-market`, nie priamo na `main`. PR zlúči druhý človek až po kontrole a zelenom CI, ideálne cez **Squash and merge**. Ochrana `main` nemusí byť vynútená plánom/oprávneniami GitHubu; nezamieňaj dohodnutý postup s technickou ochranou. Nasadenie je ručné z `main` cez panel **Aktualizácia → Aktualizovať z GitHubu**, nie samotným pushom.

## Testing & QA

`surebet/tests.py` používa obyčajné `assert` vo funkcii `run()`, nie pytest/unittest. Testy sú offline; pokrývajú vklady a zaokrúhľovanie, párovanie mien, nemennosť cache pri merge, niektoré parsovanie Polymarketu a cross-market arbitráž, kontrakt a store zberu (`surebet.ingestion.tests`: kontinuita, strata delty, falošné arbitráže), balíky stávkoviek (`surebet.bookmakers.*.tests*`, vrátane zhody starej a novej cesty Fortuny na záznamoch) a sady `surebet.fortuna*`. `python -m surebet.fortuna_validation.tests` sa spúšťa samostatne. Nové regresie pridávaj v existujúcom štýle s deterministickými `Event`/`Quote` dátami; nepoužívaj reálne API ani secrets. Arbitrážne testy adaptérov potrebujú skutočný čas (`confirmed_at=time.time()`), lebo engine číta systémové hodiny. Coverage prah kódu nie je zavedený; providery a panel vyžadujú cielené overenie zmeneného správania.

Po každej zmene spusti **testy aj demo**. Pred publikovaním over Python 3.11 a 3.14 lokálne; CI konfigurácia pre tieto verzie je zatiaľ v PR #1. Demo nie je sandbox: načíta `.env`, môže odoslať Telegram a zapisuje stav/históriu do CWD. Použi dočasný pracovný adresár, `PYTHONPATH` na koreň projektu a prázdne všetky štyri `TELEGRAM_*` premenné; kompletný bezpečný príkaz je v README. Demo tipy s Bet365 sú predvolene v `state.json` pod `provisional` (`REFERENCE_ONLY_BOOKS`). Nikdy nepúšťaj demo nad produkčnými JSON súbormi.

## Tipsport.sk LIVE feed

- Pred zmenou si prečítaj `docs/tipsport-live-feed.md` (architektúra, endpointy, protokol), `docs/tipsport-observations.md` (overené správanie) a `docs/tipsport-known-issues.md` (obmedzenia, hypotézy). Návod na spustenie je v `surebet/tipsport_feed/README.md`.
- Tok: Chrome rozšírenie (`surebet/tipsport_feed/chrome_extension`, `chrome.debugger` + CDP Network) → `receiver.py` na 127.0.0.1:8765 → `TipsportFeed` → `providers/tipsport_sk_live.py` (`TIPSPORT_SK_LIVE=1`). Parserovú logiku nekopíruj do rozšírenia ani providera.
- Rozšírenie je iba na čítanie: len `Network.enable` a `Network.getResponseBody`. Bežný LIVE kanál prenáša iba `LE`/`LMEG`/`LEDC`; výnimkou je výslovne zapnuté meranie nižšie.
- Scanner smie použiť kurzy len pri stave CONNECTED (`usable`). Pravidlá stale (medzera, chyba patchu, výpadok, vek dát, nepotvrdená kontinuita) nezmäkčuj. `TipsportSK` a `TipsportCZ` sú tá istá stávkovka (`arbitrage.book_family`).
- Pri obnove nesmie snapshot cúvnuť pod poslednú aplikovanú ani známu neprehrateľnú verziu a snímka zachytená pred stratou dát nesmie zmazať stale. Potvrdenie a pingy patria konkrétnemu WebSocketu (`FeedMessage.socket_id`). Zachytávaj aj odchádzajúce odhlásenie live namespace, nikdy odchádzajúce aplikačné dáta.
- V scanneri zachovaj celé mená z `nameFull` (nie iba priezviská `oppName`), alias `table-tennis` a konzervatívne mapovanie trhov. Futbalové totals zatiaľ neposielaj do scannera: 90-minútové pravidlá endpointu nie sú potvrdené; parser a `/odds` ich zachovávajú.
- Neznámu časť protokolu nedomýšľaj: parser ju odmietne a stav prejde do STALE. Nové zistenie zapíš na koniec `docs/tipsport-observations.md` (čo, zdroj, fakt/hypotéza, zmena, dopad) a uprav known-issues aj kód s testom. Necituj citlivé hodnoty ani celé autentifikačné požiadavky.
- Merací režim kapacity (základ 0.3.0, aktuálne rozšírenie 0.4.2) je predvolene vypnutý. Pred úpravou čítaj `docs/tipsport-capacity-test.md`. Má vlastnú frontu/seq a `/ingest-measure`; strata merania smie znížiť dôveru iba meraniu, nikdy LIVE. Všetky relevantné verejné namespaces a žiadosti o miestnosti sa merajú menami/počtami; session identita je anonymizovaná. Obsahy iba `UO`/`LM`, natívna LM REST a celý PRE-MATCH detail `/rest/offer/v3/matches/{id}`. Žiadaný odber, prijatá udalosť a overený kontrolný interval sú odlišné dôkazy.
- Meranie T1–T4 prebieha v bežnom Chrome, s vypnutým auto-resyncom. Monitor: `python -m surebet.tipsport_feed.monitor --phase T1 --out /tmp/tipsport-T1-series.jsonl` (127.0.0.1:8767). Report: `python -m surebet.tipsport_feed.capacity_report --record /tmp/tipsport-T1-capture.jsonl --series /tmp/tipsport-T1-series.jsonl --phase T1 --out /tmp/tipsport-T1-report.md`. Každý beh má nové súbory.
- PRE-MATCH experiment: `docs/tipsport-prematch-sport-experiment.md`. Výslovne zvolená športová karta, zachovaný celý úvodný detail aj po fyzickom zatvorení, iba jej MID/UO v intervale; pred novým ručným otvorením detailu explicitný koniec v popupe. Iné/neskoré UO sa nepočítajú. Žiadne zmeny znamenajú nejednoznačný výsledok, nie potvrdenú kontinuitu; kontrolný REST má časovú medzeru. Lokálne Chrome overenie: `python -m surebet.tipsport_feed.e2e_prematch_experiment`.
- Výslovne spustený automatický PRE-MATCH test jedného odkazu je ohraničená výnimka z ručného ovládania kariet: rozšírenie smie vytvoriť vlastný detail, z natívne zachyteného katalógu vybrať športovú URL, otvoriť vlastnú športovú kartu, raz obnoviť úvodný detail a fyzicky ho zatvoriť; po 15 minútach otvorí jeden kontrolný detail a uloží report. Automatizované overenie: `python -m surebet.tipsport_feed.e2e_auto_prematch`.
- LIVE variant jedného odkazu smie rovnakým ohraničeným postupom vytvoriť vlastný LIVE detail a hlavný prehľad `/live`, po príprave raz obnoviť detail pre celú natívnu LM odpoveď, fyzicky ho zatvoriť a po 15 minútach otvoriť jediný kontrolný detail. Do predikcie patria iba MID/UO z viazaného prehľadu; LE/LMEG ani skóre nenahrádzajú detailné aktualizácie. Zachovaj presnú kartu/generáciu/cestu/inštanciu/socket, neznáme údaje nie sú wildcard. T1–T4 aj bežný LIVE feed zostávajú samostatné.
- Ručný LIVE LMJPID test 0.4.2 má oddelené `stages.detail_open` a `stages.overview_only`; horný 15-minútový automat zostáva MID/UO. `live_lm_control` je pred kontrolným reloadom, nie po ňom. Predikcia prijme iba pôvodný zdroj a skoršie nezávislé metadáta fyzického socketu; `capture_start` vyradí staré ACK. Natívny WS tvar `LM {patch, version}` je doložený reálnym záznamom v zistení 47; REST má oddelenú obálku `matchPatches.patches`. Neznámy LM zostáva v dôkazoch a dá UNKNOWN. Audit prijatých meracích správ končí pôvodnou mseq kontrolnej snímky/značky rovnakého zdroja, nie jej capture časom; `getResponseBody` môže priradiť seq neskôr. Cenové okno sa tým nemení. Všetky ceny/dostupnosť/prítomnosť sa porovnávajú podľa `(oppId,eventId)`. Pri verziovej medzere alebo chybe patchu sa platnosť neobnoví ďalším patchom. Pri zmene Pythonu treba reštartovať receiver, pri zmene rozšírenia ho obnoviť; postup je v `docs/tipsport-capacity-test.md`.
- Testy: `python -m surebet.tests` (aj `tipsport_feed.tests`, `tests_live`, `tests_capacity`, `tests_monitor`, `tests_capacity_report`, `tests_live_experiment`, `tests_lmjpid_experiment`, `tests_lmjpid_stream` a exporty). Zmenu rozšírenia over cez `python -m surebet.tipsport_feed.e2e`, LIVE automat cez `python -m surebet.tipsport_feed.e2e_auto_live` a ručný LMJPID cez `python -m surebet.tipsport_feed.e2e_lmjpid`. Živý záznam na analýzu: `python -m surebet.tipsport_feed.receiver --record /tmp/…jsonl`, mimo repozitára. Pred pridaním do `fixtures/` ho skontroluj na tajné údaje. Syntetické meracie fixtures nie sú dôkazom kapacity skutočného Tipsportu.
- Surové HAR záznamy (`assets/`) obsahujú cookies a session; sú v `.gitignore` a nikdy sa necommitujú.

## PulseScore kľúč (10. 11. 2026, používateľ)
- Produkčný server používa PulseScore kľúč nepretržite (Bet365 1 req/s, každá ďalšia stávkovka 1 req/s).
- **Agenti (Codex, Claude) NESMÚ volať PulseScore API rovnakým kľúčom** – ani testovacie requesty, ani lokálny scanner.
  Server potom dostáva 429 („Bet365 /events: opakovane 429 – iný scanner na rovnakom kľúči?“) a kurzy Bet365 starnú.
- Na testy používať záznam dát zo servera (panel /api/tap.zip, `python -m surebet.replay`) alebo samostatný kľúč.

## Remote server (`feat/remote-server-*`)
- Jeden aktívny producent na stávkovku a režim: `surebet/ingestion/locks.py` (`INGEST_LOCK_DIR`) + `duplicate_producer` v `RemoteAdapter`. Nespúšťaj druhú bránu/receiver tej istej stávkovky.
- Automat na serveri potrebuje `collect_all: true`; orezané odpovede balíčky odmietnu. Kurzy Bet365 iba zo Zap receivera 8771, DOM uploady sú telemetria.
- Vývojové overenie výhradne offline: `python -m surebet.cdp_gateway.tests`, `python -m surebet.cdp_gateway.e2e` (Chrome for Testing iba proti localhost mocku), `python -m surebet.server.tests`.

