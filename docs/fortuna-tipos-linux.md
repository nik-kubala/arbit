# Fortuna + Tipos + dashboard na jednom Linux serveri

Tento trial používa natívne adaptéry, samostatný produkčný výpočet a zjednotený dashboard. **Bez samostatného súhlasu nespúšťaj príkazy `surebet.ingestion serve` nižšie:** zber PREMATCH je tiež prevádzka voči reálnym stávkovkám. LIVE, notifikácie a ostatní provideri sú vypnutí. Nepoužívaj existujúci produkčný `.env` ani PulseScore kľúč. Tieto kroky nemenia existujúce služby `surebet`/`surebet-web`.

- Fortuna (`surebet/bookmakers/fortuna/`, `surebet/fortuna/`) a Tipos (`surebet/bookmakers/tipos/`) normalizujú do pamäťových `OddsStore` a vystavia `/odds/v1/sources` a `/odds/v1/changes`.
- Scanner (`python -m surebet.main`) berie oba exporty cez `INGEST_REMOTE`, vyhodnotí čerstvé a významovo kompatibilné kurzy a zapíše `state.json` do svojho pracovného adresára. `MATCH_V2=0`, `MATCH_TIER3=0` a `MATCH_TIER3_SHADOW=0` zachovajú validované rozhodovanie. `SETTLEMENT_ENFORCED=` nezapína neschválené rozsahy. Nemeniť predvolené limity ani pravidlá, aby vznikol tip.
- Dashboard (`python -m surebet.inspector`) berie tie isté exporty, nie `state.json`; poskytuje UI, `/api/*` a históriu zmien (SQLite WAL na stávkovku). Tlačidlo **Arbitráž** je samostatná manuálna kalkulácia, nie ovládanie scanneru. `--no-ingest` vypne nepotrebný príjem push na 8791. Žiadny Docker, Node, Chrome, samostatný databázový server či migrácia databázy nie sú potrebné.

## Konfigurácia a príkazy

Vyber absolútne cesty bez medzier: `<repo>` je nemenná verzia zdrojov, `<python>` je absolútna cesta k `venv/bin/python` pre túto verziu, `<state>` je trvalý súkromný adresár mimo zdrojov. Priprav štyri zapisovateľné podadresáre `fortuna`, `tipos`, `scanner`, `dashboard` pre nerootový servisný účet. Python 3.11 alebo 3.14, `venv`, pip a závislosti z `requirements.txt`; over `import sqlite3, zoneinfo; zoneinfo.ZoneInfo('Europe/Bratislava')`. Pred výberom portov skontroluj existujúce služby a listenery; pri kolízii uprav zodpovedajúce URL aj príkazy. Nasledujúce príklady používajú loopback 8770, 8772 a 8790.

Pre každý proces použi samostatný `WorkingDirectory=<state>/<rola>` bez `.env` a nasledujúce nastavenia v jeho `EnvironmentFile` (nepreberaj prostredie produkčnej služby). Súbory nechaj s režimom 0600. Všetkým nastav `PYTHONPATH=<repo>`, `PYTHONUNBUFFERED=1`, `INGEST_REMOTE_TOKEN=`. Prázdny token je dovolený iba pre zobrazený lokálny trial; ak je nastavený, všetky štyri procesy musia mať tú istú tajnú hodnotu (`X-Odds-Token` na exportoch). Natívne PREMATCH adaptéry v tejto konfigurácii nepotrebujú konto, heslo ani API kľúč.

**Fortuna** – `ExecStart=<python> -m surebet.ingestion serve --host 127.0.0.1 --port 8770`

```dotenv
BOOKMAKERS=fortuna
INGEST_REMOTE=
FORTUNA_LIVE=0
```

**Tipos** – `ExecStart=<python> -m surebet.ingestion serve --host 127.0.0.1 --port 8772`

```dotenv
BOOKMAKERS=tipos
INGEST_REMOTE=
TIPOS_LIVE_SEC=0
```

**Scanner** – `ExecStart=<python> -m surebet.main`

```dotenv
BOOKMAKERS=fortuna,tipos
INGEST_REMOTE=fortuna=http://127.0.0.1:8770,tipos=http://127.0.0.1:8772
INGEST_SERVE=0
PROVIDERS=
PULSESCORE_OFF=1
LIVE_ENABLED=0
HYBRID_ENABLED=0
HYBRID_SHADOW=0
MATCH_V2=0
MATCH_TIER3=0
MATCH_TIER3_SHADOW=0
MATCH_STORE=0
SETTLEMENT_ENFORCED=
TELEGRAM_TOKEN=
TELEGRAM_CHAT_ID=
TELEGRAM_INFO_CHAT_ID=
TELEGRAM_LIVE_TOKEN=
TELEGRAM_LIVE_CHAT_ID=
TELEGRAM_CRYPTO_TOKEN=
TELEGRAM_CRYPTO_CHAT_ID=
ALERT_CHAT_IDS=
```

**Dashboard** – `ExecStart=<python> -m surebet.inspector --host 127.0.0.1 --port 8790 --only-export --export http://127.0.0.1:8770 --export http://127.0.0.1:8772 --history-dir <state>/dashboard/inspector_history --retain-days 7 --retain-mb 256 --min-free-mb 1024 --no-ingest`

```dotenv
LIVE_ENABLED=0
MATCH_V2=0
MATCH_TIER3=0
MATCH_TIER3_SHADOW=0
```

SQLite tabuľky sa vytvoria pri prvom príjme dát. Príklad zadrží 7 dní alebo 256 MB na stávkovku (čo nastane skôr); pod 1 GB voľného miesta zastaví perzistenciu. Skontroluj skutočný disk a ponechaj priestor aj pre WAL a logy. Scannerov `MATCH_STORE=0` nezakladá register zhôd. Zálohuj konfigurácie a stav mimo zdrojov (vrátane scannerových súborov, ak vzniknú); pre históriu použi SQLite online backup alebo kópiu po korektnom zastavení dashboardu.

### Dohľad cez systemd

Použi štyri nové samostatné jednotky `surebet-trial-fortuna.service`, `surebet-trial-tipos.service`, `surebet-trial-scanner.service`, `surebet-trial-dashboard.service`. Nie sú to historické jednotky projektu: sú to názvy pre tento izolovaný trial. Každú naplň podľa šablóny a konkrétneho `ExecStart`, bez shellového wrappera. Nevkladaj tajomstvá do jednotiek ani ich výstupov.

```ini
[Unit]
Description=Surebet trial - <role>
After=network.target

[Service]
Type=simple
User=<service-user>
WorkingDirectory=<state>/<role>
EnvironmentFile=<absolute-role-env-file>
ExecStart=<command-above>
Restart=on-failure
RestartSec=15s
KillSignal=SIGINT
TimeoutStopSec=45s
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
```

Po `systemd-analyze verify` a `systemctl daemon-reload` možno najprv overiť izolované replay procesy. **Živé procesy nechaj neaktívne, kým používateľ výslovne neschváli konkrétny rozsah a trvanie zberu.** Potom spusti zberače, over im `/odds/v1/sources` a sleduj pripravenosť jednotlivých zdrojov, až potom spusti scanner a dashboard. Po úspešnom trvale schválenom triale možno použiť `systemctl enable` na dohodnuté jednotky. Vypínaj scanner a dashboard pred zberačmi; jeden zberač možno zastaviť alebo reštartovať bez zastavenia druhého. Ak hostiteľ nemá systemd, rovnaké príkazy, samostatné cwd a env použi pod jeho existujúcim supervisorom.

## Overenie a diagnostika

1. Bez siete stávkoviek: v prázdnom dočasnom pracovnom adresári s `PYTHONPATH=<repo>` spusti `python -m surebet.tests` a `python -m surebet.main --demo --once` bez Telegramu. Pre test exportov použi `python -m surebet.inspector.devsource --port 8770 --replay fortuna` a `python -m surebet.inspector.devsource --port 8772 --replay tipos` iba ak sú tie porty voľné. Scanner a dashboard spusti s rovnakými URL v dočasných pracovných adresároch; históriu nedávaj do produkčného adresára. Porovnaj načítané zápasy a ceny na API aj v prehliadači. Replay nie je živý zber. `--demo --events 0` s `--family DemoBetA=DemoBetA --family DemoBetB=DemoBetB` na inšpektore dá izolovaný príklad kladnej arbitráže.
2. Zberač: `curl -fsS http://127.0.0.1:8770/odds/v1/sources` a to isté pre 8772. HTTP 200 s prázdnym zoznamom znamená iba pripravený HTTP server. `<python> -m surebet.ingestion status --file <state>/<role>/ingest_status.json` ukáže použiteľnosť, vek, medzery pokrytia a exportované kurzy (`PYTHONPATH=<repo>`). Nenulový návrat môže znamenať neúplné pokrytie vrátane zámerne vypnutého LIVE, nie nevyhnutne pád procesu. Na 403/429, výzvu alebo odmietnutý prístup zastav dotknutý zberač a ohlás stav. Neobchádzaj ochranu ani nezvyšuj tempo.
3. Scanner: sleduj `updated`, `sources[].events`, `events`, `surebets_count`, `provisional`, `invalid_counts` v `state.json`. Zápasy z oboch zdrojov musia mať čerstvý čas; nula surebetov nie je chyba, ak nie je žiadna platná kombinácia. Pri chýbajúcich kurzoch skontroluj stav zdroja, čas servera, expiráciu, pozastavenie a sémantiku trhu skôr než konfiguráciu arbitráže.
4. Dashboard: `curl -fsS http://127.0.0.1:8790/api/books` a `/api/odds?bk=FortunaSK` a `/api/odds?bk=Tipos`; pre detaily `/api/resolution?bk=...&fid=...`, `/api/diag?bk=...`. Otvor lokálne `http://127.0.0.1:8790` cez `ssh -N -L 8790:127.0.0.1:8790 <server>` (zvoľ lokálny port, ak je obsadený). Over tabuľku kurzov, nie len HTML alebo HTTP 200. Verejný bind, proxy a firewall nie sú súčasťou trialu. Karta Servery nemá push producentov, čo je s `--no-ingest` očakávané.
5. Služby: `systemctl status surebet-trial-fortuna.service` a `journalctl -u surebet-trial-fortuna.service -n 100 --no-pager`, obdobne pre ďalšie roly. Pri `Address already in use` urči vlastníka portu, neukončuj cudzí proces. Pri SQLite chybách over vlastníka, práva, WAL, disk a mount; databázu nemaž. Sleduj CPU/RAM, disk, vek snapshotu a počet reštartov. Na aktualizáciu priprav novú verziu vedľa starej a samostatný venv, zálohuj stav, over ju offline; pre rollback vráť pôvodné cesty jednotiek a kompatibilný stav. Neprepisuj starú verziu ani databázu bez zálohy a súhlasu.
