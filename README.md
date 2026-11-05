# Surebet scanner – prototyp

Vlastný scanner arbitráží v štýle BetBurger bota: stiahne kurzy, spáruje zápasy
medzi stávkovkami, nájde surebety, vypočíta vklady a pošle správu do Telegramu.

## Spustenie

```bash
pip install -r requirements.txt

python -m surebet.tests              # testy (výpočty overené na screenshotoch)
python -m surebet.main --demo --once # ukážka bez API kľúča
```

S reálnymi dátami:
1. Zaregistruj sa na https://the-odds-api.com (free kľúč).
2. `cp .env.example .env` a doplň `ODDS_API_KEY`.
3. `python -m surebet.main --once` – jedno skenovanie, alebo bez `--once` dookola.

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
| `surebet/matcher.py` | Párovanie zápasov medzi zdrojmi (mená, diakritika, čas, prehodené strany) |
| `surebet/providers/fortuna.py` | iFortuna.sk – vlastný scraper verejných kurzov |
| `surebet/providers/tipsport.py` | Tipsport.sk – blokuje skripty (403), zatiaľ nepoužiteľné |
| `surebet/tipsport_feed/` | Tipsport.sk LIVE – offline parser REST snapshotov a Socket.IO `LE`/`LMEG` (zatiaľ bez živého zdroja) |
| `surebet/providers/oddspapi.py` | Bet365 cez OddsPapi |
| `surebet/providers/pulsescore.py` | Tipsport CZ cez PulseScore |
| `surebet/providers/the_odds_api.py` | Zdroj kurzov – The Odds API |
| `surebet/providers/demo.py` | Ukážkové dáta na testovanie |
| `surebet/notifier.py` | Formát správy + Telegram |
| `surebet/main.py` | Hlavná slučka, deduplikácia správ, `state.json` a `surebets_history.jsonl` |
| `surebet/web.py` | Webový ovládací panel |

## Tipsport.sk a iFortuna.sk

Adaptéry čítajú verejné kurzy (prematch) z rovnakých JSON endpointov, aké používa ich web –
bez prihlásenia. Ak by stávkovka požiadavky zablokovala, adaptér to len zapíše do logu;
ochranu proti botom zámerne neobchádza.

Pokryté: futbal (1X2), tenis, stolný tenis (víťaz), basketbal (1X2 v riadnom čase aj víťaz s predĺžením).
Fortuna turnaje sú v `fortuna_tournaments.txt` (246 ks, stav 3. 11. 2026). Nové sezóny a turnaje
pribúdajú – zoznam treba raz za čas obnoviť (Claude ho vie zozbierať z ich stránky znova).
Pri všetkých 246 turnajoch trvá jeden sken Fortuny 1–2 minúty. Pre rýchlejší sken daj do
`FORTUNA_TOURNAMENTS` len ligy, ktoré sleduješ aj na Bet365.

### Tipsport LIVE – offline parser

`surebet/tipsport_feed` rekonštruuje stav live kurzov zo zachytených dát v `surebet/tipsport_feed/fixtures`
(REST snapshot + verzionované JSON Patch udalosti `LE`/`LMEG`). Nepotrebuje sieť, prihlásenie
ani Playwright. `python -m surebet.tipsport_feed` prehrá záznam a vypíše súhrn. Protokol, neisté
časti a rozhranie pre budúci oprávnený live zdroj sú v `surebet/tipsport_feed/README.md`.
Surové HAR záznamy (`assets/`) obsahujú cookies a session, preto ich git ignoruje.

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

Len čiary končiace na .5 (bez vrátenia stávky). *Fortuna posiela plnú ponuku trhov cez
websocket, nie cez bežné API – zatiaľ nepodporované.

## LIVE surebety

Beží v samostatnom vlákne každé ~3 s cez WebSocket PulseScore (PRO plán).
PulseScore povolí **len 1 WebSocket spojenie na stávkovku**, preto sa športy v ňom striedajú
(každý šport sa obnoví ~každých 5–8 s). Nespúšťaj preto scanner na dvoch miestach naraz.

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
