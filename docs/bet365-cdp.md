# Samostatný Bet365 automat (druhé okno Chrome, `tools/bet365-cdp`)

Stav 10. 11. 2026: napísané a otestované proti atrape stránky (skutočný Chrome, žiadna stávkovka). **Naživo na Bet365 neoverené.**

## Čo to je
Malý program v Node.js (bez knižníc), ktorý cez ladiaci port ovláda **dve vlastné karty (každá vo vlastnom okne)** v samostatnom Chrome
(vlastný profil `~/surebet/bet365-profil`). Nahrádza len „Bet365 automat“ z rozšírenia; zberače Fortuna/Niké/DOXXbet/Tipsport
ostávajú v rozšírení v bežnom Chrome.

- karta 1: overenia tipov pred odoslaním (hneď, majú prednosť) a detaily zápasov,
- karta 2: zoznamy zápasov (futbal J/E, tenisové turnaje T), vo voľnom čase tiež detaily.

Stránku číta **tá istá čítačka** ako rozšírenie (`extension/bet365-dom.js`) a dáta idú na server rovnakou cestou
(`/api/ingest-wanted`, `/api/ingest`), takže scanner sa nemení.

## Prečo
- overenie tipu nečaká, kým jediná karta dočíta zoznam (10. 11.: „automat nestihol odpovedať“),
- program beží mimo rozšírenia – aktualizácia rozšírenia ani reštart servera ho nezhodí,
- stránku otvára sám a číta ju až keď adresa sedí; po zmene adresy v tej istej karte ju načíta nanovo
  (10. 11.: tenisové zoznamy ukazovali starý obsah, „stránka nesedí so zápasom“).

## Pravidlá (rovnaké ako pri rozšírení)
- len čítanie; žiadne kliknutie na kurz, tiket ani účet (jediné kliknutie: nadpis trhu „Alternatívny ázijský handicap“),
- pri blokácii / výzve na overenie **okamžitý STOP** – program nič neobchádza a čaká na človeka,
- žiadne skrývanie automatizácie, žiadne proxy; tempo: v jednej karte najviac jedno otvorenie stránky za 4 s
  (`min_gap_sec` v `config.json`, najmenej 3), overenie tipu nečaká,
- adresy sa skladajú len z čísel z plánu servera,
- heslá a token zadáva len používateľ (`config.json` je len v jeho Macu, nie je v gite).

## Server
- hlásenie stavu ide na `/api/extension-heartbeat` s `source: "cdp"` -> `ingest/diagnostics/cdp.json` (rozšírenie má ďalej
  `extension.json`); `bet365_chrome.runner_alive` berie hociktoré z nich,
- kým program beží (hlásenie ≤ 30 s, aktívny), rozšírenie dostane plán s `bet365.enabled=false` a jeho automat čaká –
  stránky Bet365 nečítajú dvaja naraz. Po vypnutí programu sa automat v rozšírení do 30 s vráti sám,
- panel `/scrapers` ukazuje riadok „Samostatný automat (druhé okno Chrome)“.

## Spustenie na Macu
Dvojklik na `bet365-automat.command` (v priečinku `~/surebet/bet365-automat`). Pri prvom spustení sa opýta na adresu
servera a token, spustí samostatné okno Chrome a v ňom program pracuje. Potrebuje Node.js 22+.

## Spustenie na Windows
1. Nainštaluj Node.js LTS (22+) z nodejs.org (Windows Installer .msi) a Google Chrome.
2. Rozbaľ priečinok `bet365-automat` (súbory `main.mjs`, `core.mjs`, `cdp.mjs`, `bet365-dom.js`, `bet365-automat.cmd`,
   `bet365-automat.ps1`) napr. do `C:\Users\<meno>\surebet\bet365-automat`.
3. Dvojklik na `bet365-automat.cmd`. Pri prvom spustení sa opýta na adresu servera a token, spustí samostatné okno Chrome
   (profil `%USERPROFILE%\surebet\bet365-profil`, ladiaci port 9222 len na 127.0.0.1). Počítač počas behu neusne.
   Ak Windows ukáže „Windows ochránil váš počítač“: Ďalšie informácie -> Spustiť aj tak.
V novom profile sa treba na Bet365 prihlásiť (bez prihlásenia časť stránok „nie je k dispozícii“).

### Windows – zistenia naživo 11. 11. 2026
- **Prekryté okná = pomalé stránky.** Chrome dáva oknám, ktoré sú prekryté iným oknom, prioritu procesora „Idle“. Stránka sa
  potom kreslila 11–43 s (server odpovedal do 0,2 s), návštevy padali na čas („stránka neodpovedá“, „detail sa nenačítal
  do 20 s“) a vyzeralo to ako blokácia. `bet365-automat.ps1` preto spúšťa Chrome s prepínačmi
  `--disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-background-timer-throttling
  --disable-features=CalculateNativeWinOcclusion` (rovnaké používa štandardne puppeteer). Meranie: medián návštevy 11,6 s -> 6,4 s,
  ~49 -> ~95 návštev za 3 min. Prepínače platia až pre nanovo spustený Chrome. Kontrola: priorita procesov `chrome.exe --type=renderer`
  má byť „Normal“.
- **Alternatívny ázijský handicap sa automatu neotvoril** (server čiary pošle, stránka ich po kliknutí automatu nevykreslí;
  človeku sa trh otvorí). Neobchádzať. V `config.json` sa dá klik vypnúť: `"alt_ah": false` – číta sa len hlavná čiara (ak končí na .5)
  a záložka sa čaká 3 s namiesto 6 s.

## Testy
`node tools/bet365-cdp/test.mjs` (logika, bez Chrome) a `node tools/bet365-cdp/test-e2e.mjs` (celý program proti
skutočnému Chrome a atrape stránky; preskočí sa, ak Chrome nie je nainštalovaný).

## Návrat
Zavrieť okno programu (Ctrl+C). Do 30 s pokračuje automat v rozšírení ako doteraz. Nič iné netreba meniť.
