# Surebet scanner – prototyp

Vlastný scanner arbitráží v štýle BetBurger bota: stiahne kurzy, spáruje zápasy
medzi stávkovkami, nájde surebety, vypočíta vklady a pošle správu do Telegramu.

## Spustenie

```bash
pip install -r requirements.txt

python -m surebet.tests              # testy (výpočty overené na screenshotoch)
```

Demo načíta aj `.env` a zapisuje stav do pracovného adresára. Spúšťaj ho izolovane a bez Telegramu:

```bash
REPO="$PWD"
DEMO_DIR="$(mktemp -d)"
(
  cd "$DEMO_DIR" &&
  PYTHONPATH="$REPO" TELEGRAM_TOKEN= TELEGRAM_CHAT_ID= \
    TELEGRAM_LIVE_TOKEN= TELEGRAM_LIVE_CHAT_ID= \
    "$REPO/venv/bin/python" -m surebet.main --demo --once
)
rm -r "$DEMO_DIR"
```

Ukážkové tipy majú nohu Bet365, ktorá je predvolene len na porovnanie (`REFERENCE_ONLY_BOOKS=bet365`,
nie je na zozname legálnych webov ÚRHH). Demo ich preto zapíše do `state.json` pod `provisional`, nie
`surebets`. Ak ich chceš vidieť ako potvrdené, pridaj k premenným `REFERENCE_ONLY_BOOKS=`.

S reálnymi dátami:
1. Zaregistruj sa na https://the-odds-api.com (free kľúč).
2. `cp .env.example .env` a doplň `ODDS_API_KEY`.
3. `python -m surebet.main --once` – jedno skenovanie, alebo bez `--once` dookola.

Na samostatné diagnostické pozorovanie adaptérov bez scanneru a Telegramu použi
[lokálny Odds Inspector](docs/odds-inspector-lab.md).

Samostatný Linux server so všetkými zberačmi (Xvfb + Chromium, Node/CDP automaty, CDP brána, receivery,
systemd, Inspector, monitor CPU/RAM, nasadenie a rollback): [docs/remote-server-deployment.md](docs/remote-server-deployment.md).

Samostatné tempo, limity a diagnostika zberačov: [docs/adaptive-bookmaker-rates.md](docs/adaptive-bookmaker-rates.md).

Inkrementálny scanner (prepočet len zmenených zápasov, kontrola proti plnému výpočtu, rollback cez
`ARB_INCREMENTAL=0`/`MATCH_INCREMENTAL=0`): [docs/incremental-engine.md](docs/incremental-engine.md).

Scanner aj Inspector vyžadujú [overenú identitu zápasu](docs/verified-event-identity.md). Bez
inicializovaného registra a dostatočných dôkazov zbierajú dáta ďalej, ale nevytvárajú akčné tipy.
Čo presne bráni falošnej zhode Niké/Fortuna a kedy zanikne povolenie použiť konkrétny kurz, ukazuje [regresia publikačnej brány](docs/identity-validation-report.md).
Produkcia: vlastníctvo Mac/server, nasadenie, PREMATCH panel bez hesla a manifest nasadených revízií – [deploy/production/README.md](deploy/production/README.md), [deploy/production/manifest.json](deploy/production/manifest.json).
Architektonický graf: `graphify update .` → `graphify-out/` (generované, necommituje sa; `graphify query "<otázka>"`, `graphify path A B`). Graf nevidí dynamické importy: `surebet/cdp_gateway/gateway.py` → `surebet/bookmakers/<zdroj>/cdp_source.py` (importlib), `surebet/ingestion/registry.py` → `bookmakers/*/adapter.py` (pkgutil), broker → `deploy/bin/surebetctl` (subprocess) a systemd jednotky.

## Telegram bot

1. V Telegrame napíš **@BotFather** → `/newbot` → dostaneš `TELEGRAM_TOKEN`.
2. Napíš svojmu botovi ľubovoľnú správu, potom zisti `chat_id`
   (napr. cez @userinfobot, alebo pre skupinu pridaj bota do skupiny).
3. Doplň obe hodnoty do `.env`. Bez nich sa správy vypisujú do konzoly.

## Štruktúra

| Súbor | Čo robí |
|---|---|
| `surebet/models.py` | Dátové triedy: zápas, kurz, surebet |
| `surebet/arbitrage.py` | Výpočet arbitráže a vkladov (2- aj 3-cestné trhy, over/under) |
| `surebet/matcher.py` | Overenie identity zápasu a orientácie; fuzzy návrhy len na diagnostiku |
| `surebet/ingestion/` | Spoločný zber cez adaptéry: kontrakt kurzov, kontrola strát, most do arbitráže, pokrytie |
| `surebet/bookmakers/fortuna/` | Natívny adaptér iFortuna.sk (`BOOKMAKERS=fortuna`): PREMATCH vrátane outrightov a dostihov, voliteľný LIVE |
| `surebet/bookmakers/tipos/` | Natívny adaptér Tipos (`BOOKMAKERS=tipos`): PREMATCH a voliteľný LIVE (REST zoznam + SignalR detail) |
| `surebet/bookmakers/bet365/` | Bet365: pasívne Zap rozšírenie (voliteľný automatický režim) → receiver 8771 `/odds/v1`; Node automat iba naviguje (DOM = telemetria brány), bez PulseScore; HTTP ceny sú iba forenzné, živá prevádzka neoverená |
| `surebet/bookmakers/nike/` | Niké SK (`BOOKMAKERS=nike`): PREMATCH z Node/CDP automatu cez CDP bránu (`INGEST_REMOTE=nike=http://127.0.0.1:8780`), LIVE nie |
| `surebet/bookmakers/doxxbet/` | DOXXbet (`BOOKMAKERS=doxxbet`): PREMATCH cez CDP bránu, LIVE nie |
| `surebet/bookmakers/synottip/` | Synottip (`BOOKMAKERS=synottip`): PREMATCH cez CDP bránu (zberač zdieľaný s Tiposom, vlastná identita), LIVE nie |
| `surebet/bookmakers/stake/` | [Stake PREMATCH](surebet/bookmakers/stake/INTEGRATION.md): CDP brána, natívne trhy, rotácia turnajov a presná revalidácia jedného zápasu. Bez LIVE. |
| `surebet/bookmakers/tipsport/` | Tipsport SK: LIVE z rozšírenia (receiver 8765) + PREMATCH cez CDP bránu (`prematch-cdp`, doplnok chance.sk), `INGEST_REMOTE=tipsport=URL1\|URL2` |
| `surebet/cdp_gateway/` | CDP brána (8780): prijíma odpovede Node automatu `tools/bet365-cdp`, trvalé stavy stránok (403/429/výzva), `/odds/v1` |
| `deploy/`, `surebet/server/` | Linux server: inštalácia, systemd jednotky, `surebetctl`, `surebet-release`, monitor CPU/RAM |
| `surebet/providers/fortuna.py` | iFortuna.sk – pôvodný scraper hlavných trhov (`PROVIDERS=fortuna`, bez `BOOKMAKERS`) |
| `surebet/providers/tipsport.py` | Tipsport.sk – blokuje skripty (403), zatiaľ nepoužiteľné |
| `surebet/tipsport_feed/` | Tipsport.sk – LIVE parser, pasívne predzápasové REST snímky, dynamický katalóg, Chrome rozšírenie a receiver |
| `surebet/providers/tipsport_sk_live.py` | Tipsport.sk LIVE pre scanner (z receivera, len stav CONNECTED) |
| `surebet/providers/oddspapi.py` | Bet365 cez OddsPapi |
| `surebet/providers/pulsescore.py` | Tipsport CZ cez PulseScore |
| `surebet/providers/the_odds_api.py` | Zdroj kurzov – The Odds API |
| `surebet/providers/demo.py` | Ukážkové dáta na testovanie |
| `surebet/notifier.py` | Formát správy + Telegram |
| `surebet/main.py` | Hlavná slučka, deduplikácia správ, `state.json` a `surebets_history.jsonl` |
| `surebet/web.py` | Webový ovládací panel |

## Adaptéry stávkoviek (`BOOKMAKERS`)

Nové stávkovky sa pridávajú ako adaptéry v `surebet/bookmakers/<kľúč>/`. Adaptér zbiera **všetky** športy,
zápasy a trhy stávkovky; do arbitráže idú len trhy, ktorých význam je doložený. Čo sa vyradí, je vidieť
s dôvodom a počtom. Návrh: [docs/ingestion-architecture.md](docs/ingestion-architecture.md).

```bash
python -m surebet.ingestion list                         # dostupné adaptéry
python -m surebet.ingestion status                       # stav a pokrytie bežiaceho zberu (ingest_status.json)
python -m surebet.ingestion evidence fortuna             # pokrytie zo zaznamenaných dát
python -m surebet.ingestion explain fortuna <id zápasu>  # prečo trhy zápasu (ne)idú do arbitráže
```

Zapnutie v `.env`: `BOOKMAKERS=fortuna` (voliteľne `FORTUNA_LIVE=1`), `BOOKMAKERS=tipos` alebo oba čiarkou.
Staršie zdroje tej istej stávkovky sa tým vypnú samy (Fortuna: `PROVIDERS=fortuna`; Tipos: zberač `TIPOS_FEED`).
Natívny zber PREMATCH aj LIVE bez Chrome, rozšírenia či prihlásenia:

```bash
BOOKMAKERS=fortuna FORTUNA_LIVE=1 python -m surebet.ingestion serve
```

Proces sám spustí REST objavovanie, PREMATCH detaily, LIVE REST snímky a jeden SockJS/STOMP WebSocket.
Kontrakt `/odds/v1` poskytuje na `http://127.0.0.1:8770`; ďalší natívny collector súčasne nespúšťaj.
Odds Inspector sa pripojí bez vlastného zberu:

```bash
python -m surebet.inspector --only-export --export http://127.0.0.1:8770
```

Scanner číta ten istý proces cez `BOOKMAKERS=fortuna` a
`INGEST_REMOTE=fortuna=http://127.0.0.1:8770`; bez `INGEST_REMOTE` by spustil ďalší zber.
Natívny LIVE bol overený reálnymi aktualizáciami a exportom do inšpektora, nie iba HTTP handshake.
PREMATCH má po autorizovanej rampe R9 predvolený strop 4 požiadavky/s a 2 workery
(`FORTUNA_MIN_INTERVAL=0.25`, polovica čistej rampy 8 req/s). Existujúce hodnoty v `.env` majú prednosť
a nemenia sa automaticky. Prvý prechod celej ponuky stále trvá minúty; plošnú čerstvosť nesľubuje samotný
rate limit. Výsledky a medzery: `surebet/bookmakers/fortuna/INTEGRATION.md`, `VERIFICATION.md`, `COVERAGE.md`.
Browser collector na porte 8768 zostáva samostatná alternatíva, nie závislosť natívneho zberu.
Podrobnosti každého adaptéra sú v `surebet/bookmakers/<kľúč>/INTEGRATION.md` a `COVERAGE.md`.

Bet365: `BOOKMAKERS=bet365` a `venv/bin/python -m surebet.bookmakers.bet365.receiver` na počítači
s bežným Chrome. Samostatné rozšírenie v `surebet/bookmakers/bet365/chrome_extension` zachytáva len
používateľom otvorené pohľady; nič samo neprehľadáva ani neobnovuje. Scanner číta predvolene
`http://127.0.0.1:8771`, prípadne `INGEST_REMOTE=bet365=http://127.0.0.1:8771`. Zapnutie adaptéra vypne
iba staré PulseScore/DOM cesty Bet365, nie Tipsport. **Nie je overený živý nepretržitý feed**:
HTTP ceny sa do arbitráže nepoužijú, natívne potvrdenie expiruje najneskôr po 30 sekundách.
Postup a hranice: [Bet365 INTEGRATION.md](surebet/bookmakers/bet365/INTEGRATION.md).

Ďalšiu stávkovku integruje agent v Oh My Pi skillom `bookmaker-integration`:
`/skill:bookmaker-integration <názov> <adresa webu> [cesty k záznamom siete]`. Skill je v
`.omp/skills/bookmaker-integration/`; výsledok kontroluje
`python .omp/skills/bookmaker-integration/scripts/check_integration.py <kľúč>`.

### Inšpektor kurzov (lokálny dashboard)

Kontrola zbieraných kurzov v prehliadači: záložky zapnutých stávkoviek, kanál zmien v reálnom čase, detail
zápasu (pohyby, vek, pozastavené/odstránené/nové trhy, dôvody vyradenia z arbitráže) a ručné hľadanie arbitráží.
Nič nezbiera – číta exporty `/odds/v1`. História zmien každej stávkovky sa ukladá zvlášť do `inspector_history/`
(SQLite, predvolene 30 dní alebo 10 GB na stávkovku – čo nastane skôr). Návod: [docs/odds-inspector.md](docs/odds-inspector.md).
Viac scraper serverov do jedného dashboardu (publisher `python -m surebet.ingestion publish`, ingest :8791,
zjednotené kurzy): [docs/unified-odds-dashboard.md](docs/unified-odds-dashboard.md).
Samostatné zberače Fortuna + Tipos, scanner a dashboard na jednom Linux serveri:
[docs/fortuna-tipos-linux.md](docs/fortuna-tipos-linux.md).

```bash
INGEST_SERVE=1 python -m surebet.main          # zber + export na 127.0.0.1:8770
python -m surebet.inspector                    # http://127.0.0.1:8790
python -m surebet.inspector.devsource --demo   # testovacie dáta bez stávkovky (+ --only-export --export http://127.0.0.1:8771)
```

## Tipsport.sk a iFortuna.sk

Nasledujúci starší návod opisuje pôvodné providery (`PROVIDERS`), nie natívny adaptér
`BOOKMAKERS=fortuna` uvedený vyššie; ten objavuje katalóg automaticky.

Adaptéry čítajú verejné kurzy (prematch) z rovnakých JSON endpointov, aké používa ich web –
bez prihlásenia. Ak by stávkovka požiadavky zablokovala, adaptér to len zapíše do logu.

Pokryté: futbal (1X2), tenis, stolný tenis (víťaz), basketbal (1X2 v riadnom čase aj víťaz s predĺžením).
Fortuna turnaje sú v `fortuna_tournaments.txt` (246 ks, stav 3. 11. 2026). Nové sezóny a turnaje
pribúdajú – zoznam treba raz za čas obnoviť (Claude ho vie zozbierať z ich stránky znova).
Pri všetkých 246 turnajoch trvá jeden sken Fortuny 1–2 minúty. Pre rýchlejší sken daj do
`FORTUNA_TOURNAMENTS` len ligy, ktoré sleduješ aj na Bet365.

### Tipsport.sk z bežného Chrome: LIVE a predzápasové snímky

`surebet/tipsport_feed` rekonštruuje stav live kurzov Tipsport.sk (REST snapshot + verzionované JSON
Patch udalosti `LE`/`LMEG`). Živé dáta číta Chrome rozšírenie z otvorenej karty Tipsportu (iba čítanie)
a posiela ich lokálnemu receiveru (`python -m surebet.tipsport_feed.receiver`, stav na
http://127.0.0.1:8765/). Scanner ich použije s `TIPSPORT_SK_LIVE=1` a len pri stave CONNECTED.
Predzápasová ponuka `/kurzy` a detaily výslovne vybraných zápasov sa sledujú súbežne;
prehľad je na http://127.0.0.1:8765/prematch a katalóg na `/catalog`.
Ide o REST snímky (`SNAPSHOT_ONLY`, `usable: false`), nie potvrdený realtime feed pre arbitráž.
Rozšírenie neprechádza všetky kategórie samo a nezískava vlastnými požiadavkami kurzy z Tipsportu.
Prehľad má výber sledovanej karty aj filter športu podľa prijatých dát; odlišuje TOP výber,
ponuku športu/súťaže a vybraný detail. Kurzy zobrazuje ako zápas → skupiny trhov → nezávislé
varianty → pomenované ceny. Počty prijatej snímky a výsledku filtra sú oddelené; zbalenie trhu
žiadne kurzy neodstráni. Samostatná karta ukazuje vlastné ceny. Technické údaje pri variante
zachovávajú REST endpoint, pôvodné ID a čas, nielen adresu otvorenej stránky.
Rozšírenie **0.4.2** má aj jednoklikový 15-minútový test jedného PRE-MATCH alebo LIVE odkazu:
vlastný detail fyzicky zatvorí a overí jeho zmeny iba z viazanej športovej karty alebo hlavného LIVE prehľadu.
Na konci otvorí report s prenosným JSON. LIVE výsledok nedokazuje PRE-MATCH pokrytie ani úplnú kontinuitu.
Ručný LIVE LMJPID test navyše oddelí meranie otvoreného detailu od merania samotného prehľadu;
neznámy cenový protokol neodhaduje. Postup je v `docs/tipsport-capacity-test.md`.
Návod na spustenie je v `surebet/tipsport_feed/README.md`. Architektúra, zistenia a známe problémy sú
v `docs/tipsport-*.md`. Surové HAR záznamy (`assets/`) obsahujú cookies a session, preto ich git ignoruje.

## Bet365 cez OddsPapi a Tipsport CZ cez PulseScore (free)

Do `.env` vlož `ODDSPAPI_KEY` a `PULSESCORE_KEY`. Pre OddsPapi (API v4) raz spusti:

```
./venv/bin/python -m surebet.oddspapi_tools setup              # športy + trhy do cache, vypíše sportId
./venv/bin/python -m surebet.oddspapi_tools tournaments 10     # tournamentId pre sportId 10
```

Vybrané tournamentId zapíš do `ODDSPAPI_TOURNAMENTS` (ligy, ktoré má aj Fortuna).
Jeden request stiahne najviac 5 turnajov.

**Rozpočet free requestov na 4 dni testu** (každé sťahovanie = 1 request na turnaj / šport):

| Zdroj | Limit | Nastavenie | Spotreba za 4 dni |
|---|---|---|---|
| OddsPapi | 250 | 10 turnajov (2 req), každých 60 min | 24 × 2 × 4 = 192 (+ rezerva) |
| PulseScore | 500 | ~13 req (všetky ligy + 6 detailov), každé 3 h | 8 × 13 × 4 = 416 |

Vzorec: `interval_sec = 86400 / (limit / dni / počet_turnajov)`.

Fortuna sa skenuje každú minútu (zadarmo). Pozor: kurzy z API sú
až 30–48 minút staré – surebet vždy over priamo u stávkovky. Na ostrú prevádzku treba platený plán.
Kurzy z PulseScore sú **Tipsport.cz** – na Tipsport.sk sa môžu líšiť.

## Webový panel

Prehľad, surebety, história, log, štart/stop, nastavenia a aktualizácia cez prehliadač.

```
./venv/bin/pip install -r requirements.txt
./venv/bin/python -m surebet.web_setup      # nastaví heslo a službu surebet-web
```

Panel beží na `http://IP_SERVERA:8090`. Nové verzie nahráš v záložke **Aktualizácia**
(súbor `.env` s kľúčmi sa pri tom neprepíše). Panel zámerne nemá webový terminál.

## Spolupráca cez GitHub

1. Pred úpravou si stiahni najnovšiu verziu (`git pull`), aby ste si neprepisovali zmeny.
2. Zmeny commitni a pushni na `main` (alebo cez pull request, ak chcete kontrolu).
3. Na server ich dostaneš v paneli: **Aktualizácia → Aktualizovať z GitHubu**.
   Raz nastav v **Nastaveniach**: repozitár `miroslavmacko9-dev/surebet-scanner`, vetvu `main`
   a GitHub token len na čítanie (fine-grained token, prístup k tomuto repozitáru, Contents: Read-only).

## Rýchle nastavenie (odporúčané)

```
./venv/bin/python -m surebet.preset server   # server: Tipsport CZ + Bet365 cez PulseScore
./venv/bin/python -m surebet.preset mac      # Mac: to isté + Fortuna
```

Bet365 aj Tipsport idú cez jeden PulseScore kľúč (`PULSESCORE_KEY`). OddsPapi už netreba.

## Porovnávané trhy

| Trh | Fortuna | Bet365 | Tipsport CZ |
|---|---|---|---|
| Víťaz / 1X2 | áno | áno (všetky ligy) | áno (všetky ligy) |
| Over/under góly (futbal, 90 min) | zatiaľ nie* | áno (`BET365_DETAIL_LEAGUES`) | áno (`PULSESCORE_DETAIL_LEAGUES`) |
| Ázijský handicap (futbal, 90 min) | nie | áno (detail) | áno (detail) |
| Krížovo 1X2 × dvojitá šanca (1 vs X2, 2 vs 1X, X vs 12) | – | 1X2 | dvojitá šanca |
| Volejbal, esporty (víťaz) | – | áno | áno |

Len čiary končiace na .5 (bez vrátenia stávky). *Tabuľka opisuje staršie zdroje. Adaptér
`BOOKMAKERS=fortuna` uchováva aj plné REST detaily a LIVE aktualizácie; do arbitráže pustí iba
trhy s doloženým významom a podporovanou čiarou, ostatné zostávajú v kontrakte a inšpektore.

## LIVE surebety

Beží v samostatnom vlákne každé ~3 s cez WebSocket PulseScore (PRO plán).
PulseScore povolí **len 1 WebSocket spojenie na stávkovku**, preto sa športy v ňom striedajú
(každý šport sa obnoví ~každých 5–8 s). Druhé spojenie na ten istý kľúč dostane 429 a kurzy začnú starnúť.

- Trhy: futbal 1X2 + krížovo s dvojitou šancou, víťaz (tenis, volejbal, esporty, stolný tenis)
- Poistky: kurz starší ako `LIVE_MAX_AGE_SEC` (30 s) sa ignoruje; ak sa skóre medzi stávkovkami líši,
  zápas sa nespojí (jedna má staré dáta); live handicap sa neporovnáva (iné pravidlá).
- Nastavenia: `LIVE_ENABLED`, `LIVE_INTERVAL_SEC`, `LIVE_MIN_PROFIT` (1,5 %), `LIVE_SPORTS`.

## Zdroj kurzov – dôležité

The Odds API je dobré na začiatok, ale **nemá Tipsport ani Fortunu SK**.
Pre slovenský trh treba otestovať agregátory s väčším pokrytím, napr.
**OddsPapi** (má Fortunu PL/RO, over SK) alebo **Odds-API.io** (250+ stávkoviek).
Pred platbou si cez free tier over, či majú presne tie stávkovky, ktoré chceš.

Nový zdroj pridáš ako novú triedu v `providers/` s metódou `fetch() -> list[Event]`
a pridáš ju do `build_providers()` v `main.py`. Matcher potom zápasy z rôznych
zdrojov zlúči automaticky.

## Ďalšie kroky

- Viac trhov (handicapy, sety, polčasy) – každý trh treba presne namapovať.
- Ukladanie histórie do SQLite (koľko arbitráží, ako dlho vydržali).
- Kontrola „čerstvosti“ kurzov – zahodiť kurzy staršie ako X sekúnd.
- Live režim cez WebSocket (vyžaduje platený zdroj).

## Riziká

- Zisk nad ~10 % je takmer vždy chyba v kurze alebo zlé spárovanie – stávkovka ho môže zrušiť.
- Stávkovky (najmä Bet365) arbitrážnikov limitujú alebo zatvárajú účty.
- Kurz sa môže zmeniť medzi prvou a druhou stávkou – vtedy ostaneš s jednostrannou stávkou.

## Bet365 Chrome pilot

Voliteľný hybrid číta otvorený futbalový detail a dopĺňa starý PulseScore. Predvolene vypnuté; rozsah, obmedzenia a testy: [docs/bet365-chrome-hybrid.md](docs/bet365-chrome-hybrid.md).
