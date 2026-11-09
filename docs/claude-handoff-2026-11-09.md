# Odovzdanie pre Claude – Surebet / Bet365 hybrid

Dátum: 9. november 2026, Europe/Bratislava. Tento dokument zachytáva posledný overený stav, nie živý stav služby. Používateľ žiada pokračovanie v rozpracovanom Bet365 Chrome zberači. Pred ďalšími zmenami over aktuálnu vetvu, verziu rozšírenia a server; môžu sa medzičasom zmeniť.

## 1. Cieľ a dohoda s používateľom

- Komunikuj po slovensky. Používateľ chce konkrétny fungujúci výsledok a minimum opakovaných potvrdení.
- Vlastné Chrome kurzy Fortuna, Niké, DOXXbet a Tipsport. PulseScore poskytuje ďalšie zdroje. Zámer hybridu: čerstvé PS ponechať, staré/chýbajúce podporované trhy doplniť z Chrome. Nevyberať najvyššiu cenu z dvoch zdrojov a nemiešať strany trhu.
- Aktuálna nedokončená úloha: spoľahlivý automatický Bet365 futbalový PREMATCH zber vrátane ázijského handicapu, ktorý funguje bez pripojeného ovládania/ladenia; diagnostika v serverovom paneli.
- Zmeny najprv vetva a test. MAIN NEMENIŤ A PR NEMERGEOVAŤ bez nového výslovného pokynu. Používateľ už povolil testovacie nasadenie tejto vetvy na svoj server a aktualizácie existujúceho rozšírenia.
- Použi jeho existujúcu kartu Bet365. Nevytvárať zbytočné ďalšie okná. Nezatvárať ostatné karty. Okno zberača musí byť otvorené a neminimalizované.
- Nikdy stávky, tikety, prihlasovanie do stávkovej kancelárie, vklady, obchádzanie CAPTCHA/anti-bot/geoblokácie/proxy rotáciu. Čítame verejné dáta a otvárame bežné stránky/nadpisy trhov. Explicitná výzva alebo odmietnutie = STOP.
- PulseScore max. 1 HTTP request/s a 1 WS spojenie na stávkovku. NESPUSTIŤ paralelný reálny scanner s produkčným kľúčom. Nepridávať kontrolné PS requesty mimo existujúceho limitera. Predošlé samostatné Tipsport PS pokusy dostali 429.
- Prečítaj AGENTS.md a CLAUDE.md; staršie historické časti CLAUDE.md/docs obsahujú už neaktuálne verzie a tvrdenia „nenasadené“. Tento dokument vysvetľuje novší overený stav. Ostatné úlohy (backtest, Tipsport LIVE experiment) svojvoľne neupravuj.

## 2. GitHub, kód a nasadenie – rozlišovať tri miesta

Repo: https://github.com/miroslavmacko9-dev/surebet-scanner
Aktuálna pracovná vetva: `codex/scraper-status`.
Draft PR #6: https://github.com/miroslavmacko9-dev/surebet-scanner/pull/6
Pri poslednej kontrole otvorený, nezlúčený. PR #5 / staršie bet365-auto vetvy nie sú najnovší odovzdávací bod.

Posledný funkčný commit pred týmto dokumentom: `147e8dab3e3f5ccd250162d71ffeadb9dedb28de` (rozšírenie 1.20.3). Nasledujúci odovzdávací commit mení len dokumentáciu. Základ PR je main `18984e9bc385be8c39170ff6a7ec3135db447f89`, vrátane vtedy aktuálneho backtestu.

História tejto vetvy:
- `edc0da269d0e91a56136fbd30c7436fbe9d4bb50`: /scrapers + heartbeat/probe, extension 1.20.0.
- `49f891ed25360936c1648eb189f978090585728e`: 1.20.1, delená hlavička a zavretá AH kostra.
- `374dda6b8d9245e5bc1b39cc6ac1986cbd48c04b`: 1.20.2, tik pozadia a pauza skrytej karty.
- `147e8dab3e3f5ccd250162d71ffeadb9dedb28de`: 1.20.3, obnova MV3 relácie, alarms a lokálny denník.

SERVER: http://161.97.76.215:8090/ (existujúci panel), diagnostika http://161.97.76.215:8090/scrapers.
Server bol cez panel aktualizovaný na `edc0da2` z vetvy `codex/scraper-status` (hláška 118 súborov). `GITHUB_BRANCH` bol nastavený na túto vetvu, nastavenia/heslá/tokeny zachované. Neskoršie 1.20.1–1.20.3 boli extension-only, preto na server netreba novú Python funkcionalitu. Aktuálny serverový commit/config však znovu over; počas testu sa scanner na približne 2 minúty oneskoril a potom sa obnovil, príčina NEBOLA zistená. Služby sú `surebet` a `surebet-web` (Linux/systemd).

LOKÁLNE ROZŠÍRENIE: `/Users/richdotcom/surebet/chrome-rozsirenie`, nainštalované ako unpacked, verzia 1.20.3. ID: `makcdhemefljboeifndfpbokbjmpcnll`. Existujúci token/server sú v storage, nevypisovať ich a nežiadať ich znovu do chatu. Manifest 1.20.3 má storage + alarms. Žiadny debugger permission pre zber.

LOKÁLNY ZDROJ: `/Users/richdotcom/Documents/Codex/2026-11-09/a/work/surebet-scraper-status`.
POZOR: toto je pripravený snapshot súborov BEZ .git, nie normálny checkout. Na serióznu ďalšiu prácu checkoutni GitHub vetvu do nového adresára. Staršie snapshoty vedľa neho sú zastarané.

## 3. Architektúra a dôležité súbory

`extension/background.js`: plan z /api/ingest-wanted každých 5 s, fronta uploadov na /api/ingest (gzip), existujúce spoločné tiky 100 ms; obmedzený heartbeat každých cca 10 s. V 1.20.3 Chrome alarm `surebet-health` každých 0.5 min načíta iba vlastný serverový plán, zavolá runner.tick a heartbeat. Nepridáva Bet365/PS API requesty.

`extension/bet365-runner.js`: jedna schválená karta, `Runner.start/useTab/navigate/page/tick/restore/save`. Pevná doména, URL tvorí iba z čísla ID: `https://www.365365104.com/#/AC/B1/C1/D8/E{event_id}/F3/I1/` hlavné, `I3/` Asian. Trasa smie navyše mať P.../H... suffixy. Každá navigácia sa potvrdí pred skutočným reloadom. Kontrola vlastníctva karty a generácie. Najmenej 4 s na sekciu, 20 s bez čitateľného detailu -> STOP; loading nad 30 s -> STOP. Nezhodné mená/dátum alebo ukončený zápas sa vynechajú. Návrat na už navštívený cieľ najskôr 90 s, priority a férovosť vzdialených cieľov.

`extension/bet365-dom.js`: len otvorený viditeľný online futbalový PREMATCH detail `[role="main"]`. Dva overené varianty nadpisu:
- `.mrb-713450` = `A v B`, dátum `.mrb-383c54`.
- `.mrb-7b3bbb .mrb-c101f4` = dve mená, dátum `.mrb-625d96 .mrb-0f39a5`.
Ak sú oba nadpisy a líšia sa, odmietne. Trhy `.rrb-48`, nadpis `.rrb-e638`. Existujúce selektory cien v zdroji. Podpora SK/EN základných názvov. Len h2h, goals x.5 a AH ±x.5. Žiadne polčasy, rohy, celé/delené čiary, LIVE ani iné športy. Čerstvosť 120 s, starý nezmenený DOM sa neomladzuje. Zavretý panel s height 0px sa nečíta; alternatívny AH sa skúsi otvoriť kliknutím na nadpis. Tik pozadia volá capture aj pri brzdenom intervale stránky. Explicitná challenge/odmietnutie zastaví; právna pätička s reCAPTCHA sa za výzvu nepovažuje.

`chrome.storage.session.bet365Runner`: aktívna relácia. Pred 1.20.3 restore vždy prepínal active=false. Teraz obnoví len už aktívnu reláciu pri zapnutom collect, existujúcej pôvodnej karte a zhodnej trase. Čaká na čerstvý plán. Ručný Stop/blokácia sa neobnoví; úplný reštart prehliadača bez session stavu vyžaduje ručné Spustiť. Navštívená Map sa zatiaľ pri obnove nepersistuje.

`chrome.storage.local.bet365Trace`: max. 80 zmien stavu, popup **Diagnostika Bet365** zobrazí posledných 20. Iba čas, active/reason, phase, verejné event_id, done/skipped, observed/hidden. Nie URL/tokeny/cookies/DOM. Záznamy sú LOKÁLNE, server tento denník zatiaľ nedostáva. Reálna obrazovka denníka nebola na konci úspešne otvorená pre opakované prerušenie native ovládania; unit testy persistence/obsahu prešli.

`surebet/bet365_crawl.py::plan`: zo známych PS eventov vyberá futbal do 168 h, podporované PS trhy staršie než 120 s, jednoznačné ID. Max. 500 cieľov, v2 plán, prioritizácia skoro-surebetov/rivalov. Nie je to objavovanie celej ponuky Bet365. Úplne neznáme/chýbajúce PS trhy týmto nepribúdajú. `_ext_wanted` v `main.py` zapisuje ingest/wanted.json približne každých 10 s po merge; Bet365 overlay sa aplikuje neskôr.

`surebet/bet365_chrome.py`: validate whitelist, HTTPS/host/route ID, mená/dátum, podporované kľúče, ceny a časy. apply() používa zachytené sekcie main/asian samostatne, nové prázdne dáta rušia staré iba v rovnakej sekcii. Presné ID + konzervatívne similarity mien >=0.9 a dátum. Celý trh, čerstvý PS <=120 s má prednosť. Nepridáva trh bez pôvodného PS kontextu. Statistika `bet365_chrome` v state.json.

## 4. Serverová diagnostika

`surebet/scraper_status.py`, `scraper_page.py`, routing v web.py, `test_scraper_status.py`.
- `/scrapers`: prihlásený panel, odkaz 🧩 Zberače, obnovuje každých 5 s.
- POST `/api/extension-heartbeat`: existujúci ingest token, sanitizované metriky, aktuálny stav. Nezapisuje tajné hodnoty.
- GET `/api/scraper-status`: panel session, report heartbeat/príjem/scanner.
- POST `/api/scraper-check`: session + `X-Panel: 1`, nonce s 30 s deadline.
- Existujúce `/api/ingest-wanted` vráti nonce pending probe; extension odpovie nasledujúcim heartbeat. Test **Overiť prenos teraz** tak overí nový obojsmerný prenos, NIE platnosť konkrétneho kurzu.
- Atómové JSON `ingest/diagnostics/extension.json`, `probe.json`, RLock, .tmp -> replace. Prevádzkové dáta necommitovať.
- Heartbeat do 30 s = komunikuje. Prijaté súbory do 120 s = čerstvý príjem, NIE potvrdenie veku všetkých cien. Files nie je počet zápasov ani počet úspešných návštev, môže klesať pri čistení cache.
- Použité Chrome trhy a captured_events sú posledný snapshot scannera, nie kumulatívne počty. Kontrolovať aj vek snapshotu. 0 cieľov nepreukazuje, že všetky PS ceny sú čerstvé; môže byť výsledkom filtrov/chýbajúcich ID a pod.

## 5. Čo bolo reálne overené a čo nie

1.20.0: heartbeat/probe prešiel, štyri ostatné stávkovky prijímali dáta, Bet365 0. Neskôr automat dostal ciele, no nerozpoznal delenú hlavičku Partick – Inverness.
1.20.1: oprava hlavičky obnovila príjem, scanner použil napr. 8 trhov / 4 zápasy. Krátky test NEBOL dôkazom stabilného chodu.
1.20.2: tik pozadia + skrytie karty. Krátko fungoval, po skončení ovládania používateľ opakovane hlásil STOP „Detail sa nenačítal“ pri Anglicko – Chorvátsko (349 cieľov, 1 navštívený/9 vynechaných). Preto sa prestalo tvrdiť, že úloha je hotová. Nebolo doložené access denied/CAPTCHA ani HTTP blokovanie Bet365.

1.20.3 test 22:15:26–22:20:47 (9.11.2026): BEZ getTab/Playwright/CDP/browser debugger, zatvorený popup. Iba natívne macOS AX čítanie serverového panela v inom okne, žiadne ovládanie Bet365 počas merania.
- 22:15:40: 1 návšteva, 0 vynechaných, scanner 2 trhy/2 zápasy.
- 22:17:17: 9/7, scanner 15 trhov/13 zápasov.
- 22:18:52: 13/11, automat zapnutý, čaká na starý plán; snapshot serverového scannera starý cca 2 min. Dve chyby uploadu, potom úspešný upload.
- 22:20:47: stále zapnutý, 13/11, server po obnove posiela 0 cieľov. Automat čaká. Chrome snímky medzitým zostarli a scanner už ukazuje 0 použitých Chrome trhov.
Záver: počas tohto konkrétneho >5 min okna sa STOP nezopakoval. Nie dôkaz dlhodobej stability, kompletného zberu alebo správnosti všetkých handicapov. Reálna príčina starého zastavenia stále nie je úplne izolovaná. Obnova po vynútenom reálnom ukončení service workera bola testovaná len jednotkovo, nie kontrolovaným kill/wake v produkcii.

## 6. Otvorené veci – priority pre pokračovanie

P0: Dlhší nepripojený test (napr. 15–30 min) s časovým záznamom a SKUTOČNÝMI nenulovými cieľmi. Rozlišovať progress, čakanie na plán, hidden, stop a výpadok heartbeat. Nikdy nepovažovať pripojený debugger/otvorený popup za autonómny test. Chrome debugger môže držať worker živý: https://developer.chrome.com/docs/extensions/develop/concepts/service-workers/lifecycle/.

P0: Pri ďalšom STOP prečítať lokálny bet365Trace pred stlačením Spustiť (start vynuluje počty). Skontrolovať aktuálnu kartu, poslednú generation, waitReload, observed/hidden, čas plánu a stav workeru. Zatiaľ sa na server posiela len posledný reason, nie celá história; prípadné serverové journal rozšírenie musí byť whitelistované a obmedzené.

P1: Starnutie plánu: tick sa pri starom pláne vráti, ale entered stále beží. Po obnove s rovnakým cieľom môže okamžite dôjsť k timeoutu. Toto je podozrenie priamo z kódu, NIE opravená ani reálne potvrdená regresia. Pauza hidden už entered po zobrazení resetuje, pauza plánu nie. Doplniť deterministický test dlhého výpadku plánu a primeranú obnovu načítania bez nekonečných retry.

P1: Meno v pláne je často z merge inej kancelárie. Runner používa jednoduchý nameKey a PRESNÚ zhodu, backend matcher používa bohatšiu normalizáciu. Reálne: Partick Thistle vs Partick, Sp.Luqueno vs Sportivo Luqueno, Anglicko/Chorvátsko vs England/Croatia. Preto runner môže skipnúť použiteľné dáta; capture sa posiela nezávisle a backend časť môže prijať. Nedvíhať tolerancie naslepo, zachovať ID, čas, poradie strán a markery U21/ženy/B; navrhnúť spoločné bezpečné kanonické mená/explicitné aliasy.

P1: AH ešte nie je end-to-end potvrdený. Junior – Cucuta zobrazoval primárne -0.5,-1.0 / +0.5,+1.0 (správne odmietnuté) a zatvorený alternatívny trh s kostrou 13 stĺpcov. Oprava skúša jeho otvorenie, ale živý úspešný polovičný pár po nových opravách nebol odmeraný. Parser očakáva dva tímové stĺpce; novšie alternatívne rozloženie môže byť iné. SK/EN názvy a programatická reakcia nadpisu vyžadujú skutočné overenie. Syntetický test otvorenia/prázdnej kostry nie je dôkaz funkčnosti Bet365 UI. Nepridávať celé/delené/push čiary.

P1: Zistiť dôvod cca dvojminútového oneskorenia serverového scannera počas testu. Nereštartovať/nemeniť konfiguráciu bez diagnostiky; nepúšťať druhý scanner. Server následne posielal 0 cieľov, dôvod všetkých nulových cieľov sa samostatne neauditoval.

P2: Otestovať reálnu obnovu workeru, log bounds a manuálny Stop bez obnovenia. visited Map nie je persistovaná. Preveriť preteky restore vs prvé správy (ready sa nastaví až po obnove); interval/tick/busy brány, zmenu generácie a reloady. Nesľubovať zrkadlenie celej 349+ ponuky jednou kartou pri 120 s platnosti.

P2: Koherentná dokumentácia: docs/bet365-auto.md ešte uvádza 1.19.3 a povinné ručné spustenie po každom reštarte; časť je pre 1.20.3 historická. Staršie CLAUDE.md sekcie o 1.15/1.16 a stave nenasadené nie sú aktuálnym config dôkazom.

## 7. Testy a opakovateľnosť

Prešlo na Python 3.11 aj 3.14: plná `python -m surebet.tests`, 25 cielených `python -m unittest surebet.test_scraper_status surebet.test_bet365_chrome`, izolované demo `--demo --once`. Logy `work/bet365-wakeup-3.11.log`, `...3.14.log`. Plné testy otvárajú localhost HTTP server, sandbox ho pôvodne blokoval; po povolení prešli. NIE GitHub CI výsledok.

Osem JS sád prešlo: test-bet365-dom.mjs, test-bet365-runner.mjs, test-bet365-popup.mjs, test-heartbeat.mjs, tests.mjs, test-audit.mjs, test-hybrid.mjs, test-horizon.mjs. Nové testy worker kill/wake sú VM simulácia, nie reálny Chrome.

Bezpečné demo v normálnom checkout-e (nezapisuje produkčné JSON, neodosiela Telegram):
```sh
REPO="$(pwd)"
DEMO_DIR="$(mktemp -d)"
cd "$DEMO_DIR"
PYTHONPATH="$REPO" TELEGRAM_TOKEN= TELEGRAM_CHAT_ID= TELEGRAM_LIVE_TOKEN= TELEGRAM_LIVE_CHAT_ID= "$REPO/venv/bin/python" -m surebet.main --demo --once
```
Lokálne runtime z tejto práce sú v `.../a/work/test-python-3.11/bin/python` a `.../a/work/test-python-3.14/bin/python`. `node` nebol v shell PATH; JS sady sa spúšťali v dostupnom Node REPL. Claude môže použiť vlastný bežný Node, nevytvárať nový runtime systém projektu.

## 8. Ostatné hybridy – kontext, nie nová požiadavka na prestavbu

Fortuna/Tipsport hybrid je implementovaný v hybrid.py a ďalších docs. Čerstvý PS do 120 s má prednosť. Chrome default 120 s blízko, 360 s vzdialenejšie než 32 h; cieľový horizont max 168 h. Tipsport cielené dopĺňanie známych ID, cca 10/min, jedna nová hybridná žiadosť na sken, nie celoplošný crawl. Používateľ tvrdí, že CZ/SK Tipsport ceny porovnal; interná identita tej istej kancelárie sa nesmie zdvojiť a vytvoriť surebet sama proti sebe. Nie všeobecná záruka rovnakých cien. Niké a DOXXbet zatiaľ bez nového PS hybridu; používateľ plánoval požiadať PulseScore o ich pridanie.

Kľúčové config názvy: `PROVIDERS`, `MAX_HOURS_AHEAD` (168), `HYBRID_ENABLED`, `HYBRID_PS_MAX_AGE_SEC`, `HYBRID_CHROME_MAX_AGE_SEC`, `HYBRID_CHROME_FAR_MAX_AGE_SEC`, `HYBRID_TIPSPORT_PER_MIN`, `BET365_CHROME_HYBRID`, `GITHUB_BRANCH`. Hodnoty secretov nikdy neodovzdávať. Default v config.py NIE JE dôkazom aktuálneho .env. Pri poslednom behu Bet365 plán aj používanie Chrome fungovali, teda relevantné zapnutie bolo funkčné; dnešný stav znovu prečítaj z panela bez výpisu secretov.

## 9. Súbory pre ďalšieho agenta

V pracovnom počítači pod `/Users/richdotcom/Documents/Codex/2026-11-09/a/outputs`:
- `CLAUDE-ODOVZDANIE-2026-11-09.md`: tento dokument.
- `CLAUDE-ZACNI-TU.txt`: krátky úvodný prompt.
- `CLAUDE-HANDOFF-2026-11-09.zip`: prenosný balík poznatkov, reportu a rozšírenia (bez secretov).
- `surebet-rozsirenie-1.20.3-bet365-obnova.zip`: aktuálny unpacked extension balík.
- `bet365-bez-ladenia-1.20.3.md`: detailné meranie.
- Staršie screenshoty `bet365-1.20.1-prijem.png`, `bet365-1.20.2-stabilita.png` sú KRÁTKE STARŠIE testy. Screenshot 1.20.3 sa nepodarilo uložiť; netvrdiť, že existuje. Meranie 1.20.3 má natívne AX dôkazy v `work/bet365-unattended-samples.txt`; tento surový súbor obsahuje aj názvy iných kariet, preto nie je vo verejnom odovzdávacom balíku. Časové body sú prepísané v reporte.
- Verejná DOM snímka `work/england-dom-public.json`: len verejné hlavičky/kurzové karty England–Croatia, nie surový účet/HTML celej stránky.
- Zálohy nainštalovaného extension zdroja: `work/extension-before-1.20.0` až `...1.20.3`. Zdrojové zálohy nie sú záloha Chrome storage/tokenov.

Najprv načítaj vetvu a tento dokument, over aktuálny stav bez spustenia druhého scannera, vyber konkrétnu regresiu a dokonči dôkaz autonómneho fungovania. Neopakuj predchádzajúce tvrdenie „všetko funguje“ po pár úspešných odpovediach.
