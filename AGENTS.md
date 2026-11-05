# Repository Guidelines

## Project Overview

Python scanner arbitráží: získava kurzy, páruje zápasy medzi stávkovkami, počíta surebety a vklady, posiela Telegram upozornenia. Hlavné zdroje sú Bet365 a Tipsport CZ cez PulseScore a verejné kurzy Fortuna SK; ďalšie adaptéry sú voliteľné. Flask panel umožňuje ovládanie servera bez terminálu. S používateľmi komunikuj po slovensky, príkazy dávaj kompletné a po jednotlivých krokoch.

## Architecture & Data Flow

- `surebet/main.py`: zostaví providerov a notifikátor; `scan_once()` načíta kurzy, zavolá `matcher.merge_sources()`, potom `arbitrage.find_surebets()`, overí čerstvosť Bet365 a odošle alebo upraví upozornenia. Úspešné odoslania deduplikuje a zapisuje do histórie.
- `surebet/models.py`: dataclasses `Event`, `Quote`, `Leg`, `Surebet`. `Event.markets` má tvar `trh → výsledok → list[Quote]`, napr. `h2h → home`. `surebet/markets.py` zjednocuje významy a kľúče trhov.
- Scanner je synchronný s vláknami, nie `asyncio`: `BackgroundFeed`, `ThreadPoolExecutor`, samostatná live slučka a WebSocket rotátor. Providery poskytujú `fetch() -> list[Event]`; `Throttled` uchováva cache.
- `surebet/web.py` je samostatný Flask/Waitress proces. Číta stavové JSON súbory a ovláda scanner cez `systemctl`/`journalctl`; nezdieľa jeho pamäť. Na serveri služby `surebet` a `surebet-web` potrebujú rovnaký pracovný adresár.
- `state.json`/`live_state.json` sú snapshoty, `sent.json` deduplikácia, `surebets_history.jsonl` história a `live_research.jsonl` výskum. Sú to ignorované prevádzkové dáta, nie fixtures. Zachovaj atómové zápisy cez dočasný súbor a `os.replace`.

## Key Directories

- `surebet/`: aplikačný balík vrátane CLI, výpočtov, konfigurácie, panela a jednoduchého testovacieho modulu.
- `surebet/providers/`: prevod dát zdrojov do spoločných modelov; `live_ws.py` je live WebSocket, `live.py` REST záloha, `demo.py` offline ukážkové dáta.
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

Samostatný build ani nakonfigurovaný lint/formátovač neexistuje. `web_setup` vytvára Linux systemd službu panela; `preset server`/`preset mac` menia `.env`. Nie sú to bezpečné testovacie príkazy.

## Code Conventions & Common Patterns

- Zachovaj štýl okolia: 4 medzery, `snake_case` funkcie/premenné, `PascalCase` triedy, konštanty `UPPER_SNAKE_CASE`, typové anotácie a `from __future__ import annotations`. Texty pre používateľa a komentáre sú prevažne slovenské.
- Nového providera registruj v `main.build_providers()` a podľa potreby vo voľbách panela. Závislosti odovzdávaj jednoducho ako provider/notifikátor do existujúcich funkcií; nezavádzaj druhú infraštruktúru. Pri párovaní nemutuj vstupné eventy z cache.
- PulseScore: **max. 1 HTTP request/s a 1 WebSocket spojenie na stávkovku**. Použi zdieľaný `RateLimiter` a `WSRotator`. Limity platia len v jednom procese: nespúšťaj ďalší reálny scanner s tým istým kľúčom popri serveri.
- Nové trhy pridávaj cez `markets.py`; iba čiary končiace na `.5`, bez push/refund. Over zhodný význam u všetkých zdrojov: 90 min vs. predĺženie, poradie výsledkov, znamienko handicapu a prehodenie strán. Prispôsob parsery, výpočet, popisky a behaviorálne testy.
- HTTP chyby loguj cez `logging`, zachovaj timeouty a existujúce obmedzené retry/cache správanie. Neúspešnú notifikáciu neoznačuj ako odoslanú. Nikdy neloguj tajné hodnoty ani neobchádzaj CAPTCHA, anti-bot či geoblokáciu.
- `config.py` načítava `.env` pri importe; zmeny vyžadujú reštart procesu. Zápis nastavení rieši `envfile.py`; nové voľby panela patria aj do `web.py` `SETTINGS`/`SECRETS`.

## Important Files

- `requirements.txt`: spoločné runtime závislosti; bez lockfilu. `.env.example`: iba príklad, nie úplný zoznam; aktuálne voľby sú v `surebet/config.py`.
- `surebet/envfile.py`, `surebet/preset.py`, `surebet/web_setup.py`: nastavenia a serverový bootstrap. Setup vytvára len `surebet-web`; jednotka `surebet` už musí byť na serveri pripravená.
- `surebet/web.py` `UPDATE_ALLOWED_TOP`: aktualizácia zo ZIP/GitHubu zapisuje len povolené koreňové cesty a nemaže odstránené súbory. Nové runtime adresáre vyžadujú zmenu allowlistu. `.env` sa neprepisuje.
- `README.md`: lokálne spustenie, izolované demo a spolupráca. `.github/workflows/ci.yml`: automatické kontroly PR a `main`.

## Runtime/Tooling Preferences

Používaj Python moduly cez `python -m surebet.…`, pip a existujúci `requirements.txt`; nie Node/Bun ani nový balíčkovací systém. Produkčný panel používa Flask + Waitress, live zdroje `websocket-client`, HTTP `requests`; server vyžaduje Linux/systemd. Nikdy necommituj `.env`, API kľúče, tokeny, chat ID, heslá, `venv/` ani prevádzkové súbory.

Pracuj na krátkej vetve, napr. `fix/live-matching` alebo `feat/new-market`, nie priamo na `main`. PR zlúči druhý človek až po kontrole a zelenom CI, ideálne cez **Squash and merge**. Ochrana `main` nemusí byť vynútená plánom/oprávneniami GitHubu; nezamieňaj dohodnutý postup s technickou ochranou. Nasadenie je ručné z `main` cez panel **Aktualizácia → Aktualizovať z GitHubu**, nie samotným pushom.

## Testing & QA

`surebet/tests.py` používa obyčajné `assert` vo funkcii `run()`, nie pytest/unittest. Testy sú offline; pokrývajú vklady a zaokrúhľovanie, párovanie mien, nemennosť cache pri merge, niektoré parsovanie Polymarketu a cross-market arbitráž. Nové regresie pridávaj v existujúcom štýle s deterministickými `Event`/`Quote` dátami; nepoužívaj reálne API ani secrets. Coverage prah ani meranie nie sú zavedené; providery a panel vyžadujú cielené overenie zmeneného správania.

Po každej zmene spusti **testy aj demo**. CI ich spúšťa na Pythone 3.11 a 3.14. Demo nie je sandbox: načíta `.env`, môže odoslať Telegram a zapisuje stav/históriu do CWD. Použi dočasný pracovný adresár, `PYTHONPATH` na koreň projektu a prázdne všetky štyri `TELEGRAM_*` premenné; kompletný bezpečný príkaz je v README. Nikdy nepúšťaj demo nad produkčnými JSON súbormi.

## Tipsport.sk LIVE feed

- Pred zmenou si prečítaj `docs/tipsport-live-feed.md` (architektúra, endpointy, protokol), `docs/tipsport-observations.md` (overené správanie) a `docs/tipsport-known-issues.md` (obmedzenia, hypotézy). Návod na spustenie je v `surebet/tipsport_feed/README.md`.
- Tok: Chrome rozšírenie (`surebet/tipsport_feed/chrome_extension`, `chrome.debugger` + CDP Network) → `receiver.py` na 127.0.0.1:8765 → `TipsportFeed` → `providers/tipsport_sk_live.py` (`TIPSPORT_SK_LIVE=1`). Parserovú logiku nekopíruj do rozšírenia ani providera.
- Rozšírenie je iba na čítanie: len `Network.enable` a `Network.getResponseBody`, žiadne vlastné požiadavky na Tipsport, zmeny požiadaviek, prihlasovanie, stávky ani obchádzanie ochrany. Neposielaj hlavičky, cookies, `sid`, tokeny ani iné udalosti než `LE`/`LMEG`/`LEDC`. Proti skutočnému Tipsportu nespúšťaj automatizovaný prehliadač.
- Scanner smie použiť kurzy len pri stave CONNECTED (`usable`). Pravidlá stale (medzera, chyba patchu, výpadok, vek dát, nepotvrdená kontinuita) nezmäkčuj. `TipsportSK` a `TipsportCZ` sú tá istá stávkovka (`arbitrage.book_family`).
- Pri obnove nesmie snapshot cúvnuť pod poslednú aplikovanú ani známu neprehrateľnú verziu a snímka zachytená pred stratou dát nesmie zmazať stale. Potvrdenie a pingy patria konkrétnemu WebSocketu (`FeedMessage.socket_id`). Zachytávaj aj odchádzajúce odhlásenie live namespace, nikdy odchádzajúce aplikačné dáta.
- V scanneri zachovaj celé mená z `nameFull` (nie iba priezviská `oppName`), alias `table-tennis` a konzervatívne mapovanie trhov. Futbalové totals zatiaľ neposielaj do scannera: 90-minútové pravidlá endpointu nie sú potvrdené; parser a `/odds` ich zachovávajú.
- Neznámu časť protokolu nedomýšľaj: parser ju odmietne a stav prejde do STALE. Nové zistenie zapíš na koniec `docs/tipsport-observations.md` (čo, zdroj, fakt/hypotéza, zmena, dopad) a uprav known-issues aj kód s testom. Necituj citlivé hodnoty ani celé autentifikačné požiadavky.
- Testy: `python -m surebet.tests` (spúšťa aj `tipsport_feed.tests` a `tests_live`). Zmenu rozšírenia over cez `python -m surebet.tipsport_feed.e2e` (Chrome for Testing proti napodobenine `devmock.py`). Živý záznam na analýzu: `python -m surebet.tipsport_feed.receiver --record /tmp/…jsonl`, mimo repozitára. Pred pridaním do `fixtures/` ho skontroluj na tajné údaje.
- Surové HAR záznamy (`assets/`) obsahujú cookies a session; sú v `.gitignore` a nikdy sa necommitujú.
