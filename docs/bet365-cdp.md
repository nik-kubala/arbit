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

### Dlhodobý beh – pamäť, presnosť, pády (11. 11. 2026)
- **Pamäť:** každá návšteva načíta celú stránku Bet365 odznova a Chrome nepoužívanú pamäť sám neupratuje – okno rástlo ~250 MB/min
  (4 okná 3,4 -> 6,6 GB za 40 min). Automat preto po každých `gc_every` návštevách karty (predvolene 5) požiada Chrome o upratanie
  (`Tab.gc`, ~0,7 s, nič nejde na web) a každých `recycle_min` minút (predvolene 45) kartu vymení za novú v novom okne na pozadí
  (nový proces = všetko uvoľnené; staré okno sa zatvorí až potom, prihlásenie ostáva). 0 = vypnuté. Po výmene 4 okná ~2,7 GB.
- **Presnosť:** stránka po načítaní najprv ukáže uložený (starší) kurz a živú hodnotu doplní o 0,2–0,5 s neskôr (2 z 9 zápasov:
  1X2 2.70 -> 2.50, 3.20 -> 3.70). Automat po prvom zobrazení kurzov čaká ešte `SETTLE_SEC` (1,2 s); zmenená cena sa odošle znova.
- **Pád Chrome (Windows):** keď Chrome automatu minútu nebeží, program skončí s kódom 76 a `bet365-automat.ps1` Chrome spustí znova
  (len keď beží cez tento spúšťač, `SUREBET_RELAUNCH=1`). Po novom spustení Chrome treba prihlásenie na Bet365 – robí ho používateľ.
- **Procesor:** 4 okná ~3 jadrá (každé okno ~0,5 jadra, grafika ~0,6). Tlmenie animácií (`prefers-reduced-motion`) ušetrilo málo.
  Menej tepla hneď: `"tabs": 3` alebo vyššie `min_gap_sec` v `config.json` (pomalší zber).
- **ZAMIETNUTÉ (overené 11. 11. 2026): prechod medzi zápasmi zmenou adresy za # bez plného načítania.** Je rýchly (2,4 s vs. 10,5 s)
  a dá sa spoľahlivo spoznať, kedy stránka ukazuje nový zápas (všetky staré kartičky `.rrb-48` zmiznú, hlavička sa len prepíše),
  ALE pri 9 z 24 zápasov ukazovala takto otvorená stránka STARÝ kurz 1/X/2 (uložený obraz), ktorý sa už neaktualizoval; ostatné trhy
  sedeli. Plné načítanie malo po ustálení pravdu vždy (rozhodovalo tretie, čerstvé načítanie). Nepoužívať – posielali by sa staré kurzy.
  Ten istý uložený obraz 1/X/2 je aj prvé, čo ukáže plne načítaná stránka -> preto `SETTLE_SEC`; vo `visits.log` je `t.ups`
  (2+ = živá hodnota počas návštevy prepísala prvý obraz).

## Nezávislý zberač (`"standalone": true`, 11. 11. 2026)
Automat si sám zisťuje, čo Bet365 ponúka – plán servera nepotrebuje (zo servera berie len overenie tipu pred odoslaním).
- Katalógy: futbal `#/AS/B1/K^5/`, tenis `#/AS/B13/K^5/` (raz za hodinu). Ligy `E<číslo>`, turnaje `T<číslo>`, prehľady oblastí `J<r>`
  v dvoch zobrazeniach (bežné a „najbližších 12 hodín“ = `/I1/` pred `Q1`); riadky oboch zobrazení sa posielajú zlúčené.
- Zápasy (číslo, mená, začiatok) sa čítajú z pamäte už načítanej stránky; detaily idú pre zápasy do 48 h (`detail_hours`),
  čím bližšie k začiatku, tým častejšie (5 / 10 / 20 / 40 min).
- Nastavenia v `config.json`: `standalone`, `sports` (`["soccer","tennis"]`), `detail_hours`, `skip` (regulárny výraz líg mimo záujmu),
  `server_targets` (true = čítať aj to, čo si pýta server). Stav: `standalone.json`; prehľad: `status.json`.

### Oklieštený obsah Bet365
Bet365 prihlásenej stránke chvíľami (11. 11. väčšinu popoludnia) vracia obsah ako neprihlásenému: anglické názvy trhov, menšie ligy
chýbajú (detail zápasu „stránka už nie je k dispozícii“), záložka ázijských stávok je prázdna. Požiadavka stránky je pritom správna
(jazyk účtu), mení sa odpoveď servera; čo prepnutie spúšťa, nevieme. Automat to **neobchádza**, len rozpozná:
`status.json` -> `plan.content` (`plný` / `oklieštený`), vo `visits.log` `deg: true`. V oklieštenom obsahu sa „zápas nie je k dispozícii“
serveru nehlási (`soft`, skúsi sa o 5 min), „bez ázijských stávok“ sa nezapamätá a liga so zápasmi sa nevyradí.

## Testy
`node tools/bet365-cdp/test.mjs` (logika, bez Chrome) a `node tools/bet365-cdp/test-e2e.mjs` (celý program proti
skutočnému Chrome a atrape stránky; preskočí sa, ak Chrome nie je nainštalovaný).

## Návrat
Zavrieť okno programu (Ctrl+C). Do 30 s pokračuje automat v rozšírení ako doteraz. Nič iné netreba meniť.
