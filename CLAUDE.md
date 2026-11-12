> **Aktuálne odovzdanie (9.11.2026):** najprv prečítaj [docs/claude-handoff-2026-11-09.md](docs/claude-handoff-2026-11-09.md). Najnovšia vetva je `codex/scraper-status`, draft PR #6, rozšírenie 1.20.3. Historické poznámky nižšie o verziách a stave nasadenia nie sú aktuálny runtime dôkaz. Main bez výslovného pokynu používateľa nemeniť.

# Surebet scanner – pokyny pre Claude

Komunikuj po slovensky. Používatelia nie sú programátori – príkazy dávaj kompletné a po jednom kroku.

## Čo projekt robí
Sťahuje kurzy (Bet365 a Tipsport CZ cez PulseScore API, Fortuna SK z verejného webu), páruje
zápasy medzi stávkovkami, hľadá arbitráže (surebety) a posiela ich do Telegramu. Webový panel
(`surebet/web.py`) beží na serveri a umožňuje ovládanie bez terminálu.

## Štruktúra
- `surebet/main.py` – hlavná slučka, zápis `state.json` a `surebets_history.jsonl`
- `surebet/arbitrage.py` – výpočet surebetov a vkladov
- `surebet/matcher.py` – párovanie zápasov (mená, čas, prehodené strany)
- `surebet/markets.py` – spoločné kľúče trhov (`h2h`, `h2h_regtime`, `totals_2.5`, `ah_-1.5`)
- `surebet/providers/` – zdroje kurzov, každý má `fetch() -> list[Event]`; live: `live_ws.py` (WebSocket), `live.py` (REST záloha)
- PulseScore: max 1 request/s a max 1 WebSocket spojenie na stávkovku – používaj `RateLimiter` a `WSRotator`
- `surebet/web.py`, `web_setup.py` – panel; `preset.py` – hotové nastavenia; `envfile.py` – zápis .env
- `surebet/tipsport_feed/` – Tipsport.sk LIVE (Chrome rozšírenie iba na čítanie + receiver na 127.0.0.1); pred zmenou
  čítaj `docs/tipsport-live-feed.md`, `docs/tipsport-known-issues.md` a sekciu Tipsport v `AGENTS.md`
- Testy: `python -m surebet.tests`, ukážka bez API: `python -m surebet.main --demo --once`

## Pravidlá
- `codex/hybrid-fortuna-tipsport`: skúšobný hybrid, zatiaľ nenasadený, HYBRID_ENABLED=0.
  Dokumentácia `docs/hybrid-fortuna-tipsport.md`, rozšírenie 1.16.0. Čerstvé PS má prednosť, staré/chýbajúce
  nahradí novší Chrome trh, identita stávkovky ostáva rovnaká. Tipsport CZ/SK na výslovný pokyn používateľa
  jedna identita; neznamená všeobecnú garanciu rovnakých cien. Nové cielené Tip žiadosti 10/min, jedna za sken.
  Niké/DOXXbet zatiaľ bez hybridu. Live Tipsport test PS vrátil 429 -> neopakovať kvôli bežiacemu scanneru.
- `codex/horizont-7-dni`: pripravený 7-dňový horizont vlastnej Fortuny a PulseScore, rozšírenie 1.15.0.
  Zatiaľ nenasadené. Aktivácia vyžaduje MAX_HOURS_AHEAD=168 aj v existujúcom serverovom .env/paneli.
  Blízke zápasy majú prednosť, vzdialené kolá PulseScore po 300 s; podrobnosti v `docs/horizont-7-dni.md`.
  Táto vetva obsahuje aj predchádzajúce voliteľné pripojenie Fortuna(SK), sama ho nezapína.
- Nová Fortuna(SK) z PulseScore je pripravená na `codex/fortuna-pulsescore`, zatiaľ nenasadená.
  Pozri `docs/fortuna-pulsescore.md`. Zapnutie: pridať `fortuna-sk` do `PULSESCORE_BOOKS`; pri kľúči nahradí
  Fortuna zdroj z rozšírenia aj priamy adaptér (identita stále FortunaSK). LIVE bez zmien.
  Testy: `python -m unittest surebet.test_fortuna_pulsescore` + pôvodné testy + demo.
- Používateľ 9. 11. potvrdil: zmeny najprv na vetve; do `main` až na jeho výslovný pokyn a po overení funkčnosti.
- **Nikdy necommituj `.env`** ani API kľúče, tokeny, chat ID či heslá. Tajné hodnoty patria len do `.env`.
- Neobchádzaj ochranu stávkoviek (CAPTCHA, anti-bot, geoblokácia, rotovanie proxy) – len oficiálne API
  alebo verejné dáta v šetrnom tempe. PulseScore povoľuje max. 1 request/s na stávkovku.
- Len čiary končiace na .5 (bez vrátenia stávky). Nový trh pridaj cez `markets.py` a over, že všetky
  zdroje ho myslia rovnako (napr. 90 min vs. s predĺžením).
- Po zmene spusti `python -m surebet.tests` a demo sken.
- Pri zmene Chrome rozšírenia spusti aj `node extension/tests.mjs` (simulácia bez siete).

## Nasadenie na server
**Od 8. 11. 2026 22:27 (používateľ): zmeny rob na vetvách (branch), `main` meniť až keď používateľ povie, že to tam pushneme.**
Server sa aktualizuje len z `main`.
Server (Contabo) beží ako systemd služby `surebet` a `surebet-web`. Po pushnutí na `main` stačí v paneli
kliknúť **Aktualizácia → Aktualizovať z GitHubu**. `.env` na serveri sa pri tom neprepisuje.

## Predchádzajúce nastavenia (na porovnanie / návrat)
- **Overovanie Bet365 do 5. 11. 2026 (commit 2d105c5):** `BET365_VERIFY_AGE_SEC=180`, `BET365_VERIFY_PER_MIN=20`,
  odoslané tipy bez prednosti (`BET365_TRACK_SEC=0`). Od e356078: 60 / 30 / 30 s.
  Návrat bez zmeny kódu: tieto 3 hodnoty zapísať do `.env` na serveri a reštartovať scanner.
  Porovnať podľa `tips_tracking.jsonl` (ako dlho tipy platili) a počtu tipov v `surebets_history.jsonl`.
  **5. 11. 2026 používateľ zmenu odmietol – vrátené na 180 / 20 / 0** (prematch Bet365 nájdenie surebetov
  nesmie byť pomalšie). Nemeniť bez jeho súhlasu.
  **6. 11. 2026 22:44 používateľ súhlasil s 60 s / 30 za min** (predvolené v config.py), lebo detail líg Bet365 ide
  už len každé 3 min (`BET365_DETAIL_INTERVAL_SEC=180`) a overovanie beží na pozadí – ligy sa tým nespomalia.
- **Presnosť „Vydržal“ (sledovanie tipov, `tracker.py`):** s pôvodným nastavením je údaj len horná hranica –
  Bet365 prematch ±3 min, Pinnacle/Orbit/Tipsport ±1 min, live ±3 s. Používateľ chce: keď budeme raz potrebovať
  PRESNÉ výsledky, vrátiť sa k tomuto bodu. Možnosť: `BET365_TRACK_SEC=30` (+ prípadne `BET365_VERIFY_AGE_SEC=60`,
  `BET365_VERIFY_PER_MIN=30`) – Bet365 ±30 s, ale vo večernej špičke nové Bet365 surebety až o ~20–40 s neskôr
  (kolo líg ~1,9 -> ~2,6 min). Zapnúť len na čas merania a len s jeho súhlasom.
- **Chrome rozšírenie (`extension/`, 7. 11. 2026):** používateľ výslovne chce obnovovanie kariet stávkoviek každých 5 s
  (beží v jeho vlastnom Chrome, riziko blokovania IP/účtu pozná). Predvolené `reloadSec=5`, 0 = vypnuté.
- **7. 11. 2026: nové stávkovky (rozšírenie Fortuna/Niké/DOXXbet) len PREMATCH.** Live z nich nezbierať ani nerozvíjať
  (parsery v `providers/extension.py` live zápasy a začaté zápasy zahadzujú).
- **7. 11. 2026 00:51: LIVE úplne vypnuté (`LIVE_ENABLED=0` v .env na serveri)** – používateľ sa zameriava len na prematch,
  aj pri PulseScore. Live nerozvíjať; zapnúť späť len na jeho žiadosť (Nastavenia → LIVE_ENABLED=1).
- **7. 11. 2026: hokej** – Bet365 výpis líg má len Money Line (s predĺžením), Tipsport riadny čas 1/X/2 + dvojtip.
  Pridaný `Bet365HockeyDetail` (detail zápasu: „3-Way“ riadok Money Line = 1/X/2 riadny čas, „Double Chance“),
  max. 8 req/min. **Vypnuté (predvolené 0)** – používateľ 7. 11.: limit Bet365 teraz len pre futbal; hokej a tenis
  pôjdu cez ďalší účet PulseScore (`BET365_HOCKEY_DETAIL=1` zapne). Limit Bet365 (1 req/s) je takmer plný – nové Bet365 requesty
  (napr. tenis gamy/handicap z detailu) len so súhlasom používateľa, spomaľujú overovanie futbalu.
- Párovanie: predvýber podľa začiatkov slov (`_prefixes` v matcher.py) – bez neho sken so 7 zdrojmi trval 20 s.
- **7. 11. 2026 09:19: hokej úplne vypnutý** (`OFF_SPORTS=ice-hockey` predvolené v config.py) – nesťahuje sa, neporovnáva,
  nechodí do Telegramu (ani z rozšírenia). Zapnúť späť: v .env `OFF_SPORTS=` (prázdne) – len na žiadosť používateľa.
- **Nevolať `/api/debug-ps` opakovane** – pri plnom limite Bet365 PulseScore po opakovaných 429 pozastaví kľúč (~1 min)
  a scanner vtedy nedostáva dáta (7. 11. sa to stalo). Najviac 1 pokus, inak počkať.
- **7. 11. 2026 16:25: tempo zberu rozšírenia až 5 req/s na stávkovku** – výslovná požiadavka používateľa na test
  (jeho Chrome, neprihlásený, riziko blokovania IP pozná). Pri CAPTCHA/blokovaní znížiť. Server číta dáta z rozšírenia každé 3 s.
- **7. 11. 2026 ~17:05: DOXXbet začal pri tempe 5 req/s vracať 403 (blokovanie IP používateľa).** Rozšírenie 1.8.1:
  DOXXbet max. 1,5 req/s (17:42 na žiadosť používateľa strop 3/s, po prvom 403 späť 1,5/s), pri 403/429 zber na danej stávkovke 30 min stojí (hlásenie `ingest/blocked.json`, panel ⛔).
- **7. 11. 2026: overenie Tipsportu pred odoslaním (rozšírenie 1.9, `TIPSPORT_WEB_VERIFY=1`)** – pred každým tipom
  s Tipsportom scanner požiada rozšírenie (karta tipsport.sk v okne na zber) o 1 požiadavku `/rest/offer/v3/matches/ID`;
  tip ide von len ak s čerstvým kurzom platí (poznámka ✅ v správe). Bez odpovede do 8 s ide tip s ⚠️. Tipsport
  sa NEzbiera celý (používateľ tam podáva tikety – riziko účtu), len 1 zápas na tip.
  Navyše: čerstvé dáta z tipsport.sk (≤ 45 s) nahrádzajú kurzy TipsportCZ z PulseScore už pri hľadaní surebetov
  (`_tipsport_overlay`) a pri „takmer surebetoch“ s Tipsportom sa zápas dotiahne vopred (`_tipsport_near`, `TIPSPORT_NEAR_PER_MIN` – 7. 11. 17:37 používateľ súhlasil so zvýšením na 15/min; nastaviteľné v paneli).
- **7. 11. 2026 17:44: tempo rozšírenia až 10 req/s (Fortuna, Niké)** – výslovná požiadavka používateľa. DOXXbet strop 3/s.
  Po 403/429 karta stojí 30 min a jej strop klesne na 75 % (používateľ). Cielené „skúšanie, kedy zablokujú“ nerobiť.
- **7. 11. 2026 18:20: Bet365 detail líg kratšie kolo** (používateľ: „aby to nebolo 7 min“) – pauza `BET365_DETAIL_INTERVAL_SEC=30`,
  ligy so zápasom do 12 h každé kolo (`BET365_DETAIL_HOT_HOURS`), ostatné raz za 10 min (`BET365_DETAIL_WARM_SEC`),
  poradie od najbližšieho zápasu. 2 ligy naraz (`BET365_DETAIL_WORKERS=2`) skúšané 18:23 – PulseScore hneď vracal 429 (ráta aj súbežné requesty) -> späť 1, nemeniť. Výsledok: horúce kolo ~37 líg za ~2 min (+30 s pauza) namiesto ~7 min. Pozor: viac reštartov scannera za pár minút = 429 ~1 min. Overovanie Bet365: najprv tipy do Telegramu, tiché (Pinnacle, Fortuna…) len zo zvyšku limitu.
- **8. 11. 2026 00:10: falošné vysoké zisky (7. 11. salvadorská liga 11–22 %, Bet365 X2 v PulseScore zamrznutý 5 min)** –
  tip nad `WARN_ABOVE` ide len keď sú všetky kurzy ≤ `HIGH_PROFIT_MAX_AGE_SEC` (120 s). Keď Chrome s rozšírením nebeží
  (žiadny dotaz na /api/ingest-verify 20 s, súbor `ingest/verify_poll`), Tipsport overenie sa nečaká 8 s – tip ide hneď s ⚠️.
  Úprava pôvodnej správy len do `EDIT_WINDOW_SEC` (300 s) od prvého odoslania, potom nová správa (Telegram pri úprave nepípne).
  Tipy s Tipsportom bez overenia sa NEblokujú (pri vypnutom Macu by nechodil žiadny) – zmeniť len so súhlasom používateľa.
- **8. 11. 2026 04:00: vek kurzu Bet365 podľa záložky** – detail zápasu (`Bet365Event`) mal ako čas všetkých kurzov
  najnovší čas zo všetkých záložiek, takže stará záložka (napr. Alternatívne – Počet gólov) sa tvárila ako 1 min stará.
  Teraz každý kurz nesie čas svojej záložky a rovnaký trh sa berie z najčerstvejšej záložky.
  **8. 11. 04:06 používateľ: skúsiť `BET365_MAX_SEND_AGE_MIN=5`** (predtým 15). Zastavené tipy v logu „Starý Bet365: …“ – po hodine vyhodnotiť.
- **8. 11. 2026 04:10: tip s Bet365, ktorý sa nedá overiť detailom (iný šport ako futbal/tenis, napr. volejbal, alebo bez veku kurzu), sa NEposiela** – volejbal Himeji: tip 1.7273, Bet365 už 1.44. Overovanie volejbalu = ďalšie Bet365 requesty, len so súhlasom.
- **8. 11. 2026 04:20: Bet365 „mimo trhu“** (používateľ dal voľnú ruku: „urob s tým niečo“) – tip sa neposiela, ak je kurz Bet365
  o viac ako `BET365_OFFMARKET_PCT` (3 %) nad férovým kurzom Pinnacle/Betfair bez marže (`FAIR_BOOKS`, dvojtip z 1X2).
  Bez ďalších Bet365 requestov. Diagnostika `b365_fair` pri každom surebete v state.json, log „Bet365 mimo trhu: …“.
  /api/debug-ps 04:14 vrátil 429 (limit plný) – neopakovať.
  Ostré referencie: Pinnacle, Betfair (Orbit), Stake – prah 3 %. Bez nich mäkké Tipsport/Fortuna/Niké/DOXX – prah 8 %
  (`BET365_OFFMARKET_SOFT_PCT`; surebet proti mäkkej stávkovke je vždy o jej maržu nad jej férovým kurzom).
  Zistenie 04:20: tiché surebety Bet365 vs. Pinnacle mali Bet365 +10 až +90 % nad férovým kurzom pri „veku“ 2–4 min –
  čas updatedAt z PulseScore pri Bet365 nezaručuje čerstvý kurz.
  Navyše `BET365_EVENT_STALE_PCT` (10 %): keď je HOCIJAKÝ kurz Bet365 v zápase 10 % nad ostrým férovým kurzom, celý zápas
  na Bet365 je starý -> žiadny tip s Bet365 z neho (Villarreal B pod 2.5 +18 % => aj pod 3.5; Maledivy AH +0.5 +23 %).
  Mäkké referencie nikdy nezahŕňajú stávkovku druhej nohy surebetu.
- **8. 11. 2026 19:45: používateľ 5 h bez tipu** – súhrn zastavených tipov do Telegramu každých 10 min (log „Za 10 min: …“,
  súbor `blocked_stats.jsonl`, panel GET `/api/blocked`) – podľa neho uvoľniť ten filter, ktorý zastavuje najviac.
- **8. 11. 2026 21:10: párovanie zápasov (test na uložených dátach 6. 11.)** – tenis: Bet365 dáva čas začiatku programu
  (13:00), Tipsport odhad (18:00) -> `LOOSE_TIME` tenis 8 h, mená ≥ 0.9, kandidáti z celého okna (`WIDE_SCAN`); +12 párov
  Bet365–Tipsport z ~120. „W.“ ako iniciála („S.W.Hsieh“) už nie je „ženy“. Futbal: rovnaký čas (≤ 5 min) + jeden tím ≥ 0.9
  a druhý ≥ 0.55, alebo jeden ≥ 0.95 a druhý ≥ 0.35 (dlhé meno); CZ/SK krajiny (`COUNTRY_PHRASES`), aliasy (Nottm Forest,
  Man City, Athletic Club, PSG…); +34 párov Bet365–Tipsport. Chybné spojenia na vzorke: 0 (Crystal Palace–Liverpool vs.
  –Charlton ostáva oddelené).
- **8. 11. 2026 21:15: Bet365 „pod trhom“ smie byť starší** – keď kurz Bet365 v tipe NIE JE nad férovým kurzom
  Pinnacle/Betfair/Stake (a zápas nie je starý), platí limit `BET365_FAIR_OK_MAX_AGE_MIN` (15 min) namiesto 5 min a prejde
  aj tenis/volejbal bez veku kurzu. Starý kurz je nebezpečný len nad trhom. Cieľ: vrátiť tipy po 5 h bez tipu.
- **8. 11. 2026 22:30: duplicitné tipy** (Jasika O./Jasika Omar, Feldbausch, Halys 3×, Lens 2×) – kľúč odoslaného zápasu bral
  mená prvého zdroja (Niké/DOXX/Tipsport podľa toho, kto zápas práve mal). Teraz `_stable_ekey`: ID zápasu na Bet365 (FI)
  + Tipsport (z odkazu); starý kľúč sa ešte kontroluje kvôli už odoslaným.
- **8. 11. 2026 22:35: slovenské stávkovky do Telegramu** – používateľ: „kľudne nech sa posielajú“. `SILENT_BOOKS` na serveri
  = `pinnacle,orbit,stake` (Fortuna/Niké/DOXXbet už nie sú tiché). Kontrola kurzov vs. Pinnacle: mediány 0,96–1,0, minimum odchýlok.
- **Vetva `feature/sk-viac-sportov` (rozšírenie 1.11.0):** Niké volejbal (sportId 13, „Víťaz zápasu“), Fortuna volejbal 3 strany,
  Fortuna detail (všetky trhy) pre najbližšie futbalové zápasy každé 2 min, max. 80 za kolo – používateľ súhlasil s viac požiadavkami.
- **8. 11. 2026 22:46: DOXXbet znova 403 už pri ~1,9 req/s** (zber stojí 30 min). Na vetve `feature/sk-viac-sportov`
  strop DOXXbet 1,2/s, po bloku ×0,75 až na 0,5/s. Čerstvosť 22:50 (medián): Fortuna 10 s, Niké 9 s, Tipsport 17 s,
  Betfair 14 s, Stake 4 min, Pinnacle 5,4 min, Bet365 18 min – pomalé sú len zdroje z PulseScore (ich vlastný čas obnovy).
- **8. 11. 2026 23:08 – ZÁLOHA STAVU pred skúšaním Bet365 API v3** (používateľ: „zapamätaj si, ako to je teraz, aby sme to mohli vrátiť“).
  Kód: `main` commit **918c8ef** (návrat: `git revert` novších commitov alebo vrátiť súbory na 918c8ef, push na main, v paneli
  Aktualizovať z GitHubu). Bet365 ide cez **v2** (`/api/v2/bet365`: Bet365Main výpis líg, Bet365Detail 93 líg, overovanie `/events/{fi}`).
  .env na serveri (Bet365/PulseScore časť): SILENT_BOOKS=pinnacle,orbit,stake; MAX_PROFIT=30; WARN_ABOVE=10;
  BET365_MAX_SEND_AGE_MIN=5; BET365_OFFMARKET_PCT=3; BET365_FAIR_OK_MAX_AGE_MIN=15; BET365_EVENT_STALE_PCT=10;
  BET365_OFFMARKET_SOFT_PCT=8; PULSESCORE_RPS=1; BET365_INTERVAL_SEC=60; BET365_DETAIL_INTERVAL_SEC=30;
  BET365_DETAIL_HOT_HOURS=12; BET365_DETAIL_WARM_SEC=600; BET365_SPORTS=soccer,tennis,volleyball,esports,ice-hockey;
  PULSESCORE_BOOKS=ps3838,orbitxch,stake; OFF_SPORTS (predvolené ice-hockey). Rozšírenie v Chrome: 1.11.0.
  v3 dokumentácia: https://api.pulsescore.net/v3/bet365/doc (JSON: /v3/bet365/doc-json) – limit PRO 1 req/s **na každý endpoint zvlášť**,
  `/soccer/events?page&limit` (max 30) s plnými trhmi, `/<šport>/events/{eventId}`.
- **8. 11. 2026 23:20: výsledok testu Bet365 v3 – NEPOMÁHA, vrátené** (skúšobný kód zrušený revertom). v3 má **rovnaké kurzy
  a rovnaké časy** ako v2 (porovnané 3 zápasy v tej istej sekunde: totožné kurzy 1X2, góly, AH, dvojtip; časy trhov ±10 s) – je to
  len iný tvar tých istých dát PulseScore. Limit zdieľa s v2 („1 request per second per bookmaker“), dokumentácia o limite na endpoint
  neplatí. Strana `/soccer/events` = 30 zápasov, ~6,5 MB (aj hráčske stávky), spolu len 528 zápasov. Zistenie: blízke zápasy majú
  v PulseScore čerstvé kurzy (sekundy až ~1,5 min), staré sú hlavne vzdialenejšie zápasy a sekcia „Popular“ (Full Time Result).
- **8. 11. 2026 23:45: CHYBA Fortuna futbal (rozšírenie 1.11.1, vetva `fix/fortuna-strany`)** – zoznam zápasov končil po 1. strane,
  ak na nej nebol žiadny zápas v okne 32 h. 1. strana futbalu (200) mala 0 takých, zápasy boli na 2.–3. strane -> z Fortuny sa
  futbal takmer nezbieral. Teraz všetky strany do `hasNext=false`. Detail Fortuny pre zápasy do 24 h (bolo 12 h).
- **8. 11. 2026 23:55: hokej a volejbal – ďalšie trhy (vetva `feature/hokej-volejbal-trhy`, rozšírenie 1.12.0)** – používateľ:
  „pridaj góly nad/pod, handicapy na hokeji, volejbal sety“ + hokej späť zapnúť (`OFF_SPORTS=`), Bet365 hokej detail zapnúť.
  Nové kľúče: `rt_` = hokej RIADNY ČAS (rt_totals_X, rt_ah_X), bez predpony = do rozhodnutia (s predĺžením, ako Bet365/Tipsport);
  `sets_` = volejbal sety (sets_totals_3.5, sets_ah_-1.5). Fortuna: „Počet gólov v zápase“→rt_, „do rozhodnutia“→bez predpony,
  „Handicap v zápase“/„do rozhodnutia“, „Víťaz zápasu do rozhodnutia“→h2h (predtým sa nečítal!), „Počet setov v zápase“,
  „Handicap setov v zápase“. Niké (sportId 3 hokej): „Zápas“→h2h_regtime+dc, „Víťaz zápasu do rozhodnutia“→h2h,
  „Počet gólov v zápase“→rt_, „do rozhodnutia“, „Handicap“→rt_ah; volejbal „Počet setov“, „Handicap sety“.
  Tipsport (PulseScore) hokej góly bez „do rozhodnutí“ → rt_totals (len TipsportCZ; Pinnacle/Stake hokej = s predĺžením, nepoužité).
  DOXXbet hokej/volejbal trhy zatiaľ nie (len víťaz). Bet365 volejbal sety zatiaľ nie (nové Bet365 požiadavky).
- **8. 11. 2026 23:55: menej overovania Bet365 (vetva `feature/menej-overovania`)** – návrh používateľa: neplytvať požiadavkami,
  porovnať s ostrým trhom (Betfair/Pinnacle). `BET365_VERIFY_SKIP_AT_FAIR=1`: tip, kde kurz Bet365 NIE JE nad férovým kurzom
  Pinnacle/Betfair/Stake, sa neoveruje (stačí aj starší kurz, limit 15 min). `BET365_VERIFY_SKIP_SILENT=1`: tiché tipy sa neoverujú.
  Overuje sa len Bet365 nad trhom alebo bez porovnania. Meranie v logu „Za 10 min: … Bet365 overenie: posledná minúta X, ušetrené Y“
  a v `/api/blocked` (`_b365_verify_last_min`, `_b365_verify_skipped`). Návrat: obe na 0 v .env.
- **9. 11. 2026 00:15: vetva `diag/parovanie`** – v state.json `market_families` (stávkovka → šport → druh trhu → počet kurzov,
  napr. icehockey rt_totals) a `near_misses` (raz za 5 min, ~0,5 s: nespárované zápasy s podobným menom v blízkom čase, bez spoločnej
  stávkovky – kandidáti na aliasy). Na uložených dátach našlo: Penybont/Pen-y-Bont, Dinamo Bucharest/Bucuresti, HUSA/Hassania Agadir,
  AB/AB Gladsaxe, Limonest… – doplnené aliasy a CITY bucharest→bucuresti.
- **9. 11. 2026 00:20: vetva `feature/doxx-hokej`** – DOXXbet hokej z detailu: „Výsledok“ → h2h_regtime, uf:18 „Počet gólov“ →
  rt_totals_ (riadny čas; DOXX nemá samostatné góly s predĺžením). Overiť po nasadení v `market_families`/porovnaním s Fortuna rt_.
- **9. 11. 2026 00:20 (používateľ: „urobme to“):** server číta dáta z rozšírenia každé 2 s (bolo 5), čakanie na overenie
  Tipsportu `TIPSPORT_WEB_WAIT` 5 s (bolo 8), v paneli (Prehľad) tabuľka „Čerstvosť kurzov“ podľa stávkovky (state.books).
  Zostáva: DOXXbet volejbal sety (čaká na vzorku dát), Bet365 volejbal sety / častejšie ligy podľa merania úspory overovania.
- **9. 11. 2026 00:30: vetva `fix/wanted-sporty`** – CHYBA: zoznam „wanted“ pre rozšírenie bral len futbal, takže Niké a DOXXbet
  nesťahovali detail hokeja a volejbalu (góly, handicap, sety) – teraz futbal, hokej, volejbal.
- **9. 11. 2026 00:25: vetva `fix/nazvy-2`** – z `near_misses` na živých dátach: tenis viac iniciál („Friend J.D.H.“ = „Jay Friend“),
  štvorhra s dvojitým priezviskom („Melichar-Martinez N.“ = „Nicole Melichar“), ruské juniorky MHK/JHC/MHC ako šum, aliasy
  (Kafr Qasem/Kfar Kasem, Hap.Afula, San Sebastian B = Real Sociedad B, ASU Poli, Krídla Sovietov, Sibírski Snajperi, Torpedo NN,
  Técnico Un.). Prvý živý stav 00:20: hokej Tipsport rt_totals 86, Fortuna rt_ len 2 (detaily sa ešte len rozbiehajú),
  Niké/DOXX hokej len víťaz (detail len pre „wanted“), volejbal sety zatiaľ nikde – kontrolovať ráno.
- **9. 11. 2026 00:30: CHYBA Fortuna detail (vetva `fix/fortuna-detail`, rozšírenie 1.12.1)** – detail zápasu sa ukladal pod
  zakódovaným ID z adresy („ufo%3Amtch%3A…“), zápasy majú „ufo:mtch:…“ -> detail sa NIKDY nespároval: Fortuna mala len 1X2/dvojtip
  (góly 8 kurzov, handicap 0 vs. Tipsport góly 380). Teraz `unquote` + detail a prehľad sa spájajú (každý kurz s časom svojho zdroja,
  pri rovnakom trhu novší). Detail max. 150 zápasov za kolo (bolo 80).
- **9. 11. 2026 00:40: vetva `feature/rychlost-zber` (rozšírenie 1.13.0)** – používateľ: „priestor ako to zrýchliť“.
  Meranie 00:34: limit Bet365 využitý len ~15 z 60 req/min (v noci 89 z 93 líg „vzdialených“, kolo 3 s + pauza 30 s).
  (1) Voľný limit (`RateLimiter.used`): keď za minútu išlo < `BET365_SPARE_BELOW` (35), detail líg s pauzou 8 s
  (`BET365_DETAIL_SPARE_SEC`) a vzdialené ligy každých 5 min (`BET365_DETAIL_WARM_SPARE_SEC`). Vo večernej špičke sa nič nemení.
  (2) Predstih Bet365 (`BET365_NEAR_PREFETCH`): zápasy blízko surebetu (≥ `BET365_NEAR_PCT` -3 %) – čerstvý detail
  `/events/{fi}` na pozadí, len pri využití < 45/min, max. 20/min, nie keď čaká overenie (má prednosť). Limit overení ráta
  len overenia (`fetched_last_minute(kind)`).
  (3) `_b365_overlay`: čerstvý detail zápasu z pamäte (≤ 3 min, novší ako výpis ligy) sa použije UŽ PRI HĽADANÍ surebetov,
  len trhy, ktoré detail má. Diagnostika: state `b365_budget`, log „Bet365 limit: posledná minúta X/60…“ každých 10 min.
  (4) Rozšírenie: „horúce“ zápasy (≥ `EXT_HOT_PCT` -2 %, max. 15, DOXX 5) v `wanted.json` -> obnova detailu každých 6 s
  (DOXX 10 s) v samostatnej slučke; wanted.json každých 10 s (bolo 30), background ho číta každých 5 s (bolo 20).
  Návrat: `BET365_SPARE_BELOW=0`, `BET365_NEAR_PREFETCH=0`, `EXT_HOT_MAX=0`, `EXT_HOT_MAX_DOXX=0`.
  Možnosť na neskôr: DOXXbet/Niké posielajú zmeny kurzov cez WebSocket (DOXX SignalR „OddsChanged [id, kurz, stav]“), ale len
  pre to, čo má stránka otvorené, a rozšírenie z odpovedí ID kurzov zahadzuje – nespracované.
  **9. 11. 10:05 používateľ: do main len časť rozšírenia (4); Bet365 (1–3) „doriešime spolu“** – v kóde, ale vypnuté:
  `BET365_SPARE_BELOW=0`, `BET365_NEAR_PREFETCH=0`, `BET365_OVERLAY=0` (zapnúť: 35 / 1 / 1).
- **9. 11. 2026 10:10: Bet365 bez overovania (vetva `feature/b365-bez-overovania`)** – používateľ: „nechceme míňať požiadavky
  na overovanie pre Bet365, nech sa kurzy overujú niekde inde“. `BET365_VERIFY_FETCH=0`: žiadne `/events/{fi}` pred odoslaním;
  ostávajú filtre bez requestov (vek kurzu 5/15 min, mimo trhu 3 %/8 %, starý zápas 10 %, neoverený šport). Celý limit ide na ligy:
  pauza medzi kolami 3 s (`BET365_DETAIL_SPARE_SEC`, namiesto 30 s), vzdialené ligy každých 5 min pri využití < 50/min.
  Príčina 429 (141 od polnoci): RateLimiter strážil len začiatky requestov 1 s od seba, ale liga (8–15 MB) sa sťahuje niekoľko s
  a medzitým začal ďalší request (zoznam, hokej) -> súbežné requesty = 429. Teraz `RateLimiter.exclusive`: requesty Bet365
  sa neprekrývajú. Návrat: `BET365_VERIFY_FETCH=1` (overovanie + pauza 30 s ako predtým).
- **9. 11. 2026 11:05: CHYBA – tip so ziskom -1,33 % v Telegrame (vetva `fix/zaporne-tipy`)** – po `BET365_VERIFY_FETCH=0`
  `_verify_bet365` vracal vstup bez filtra, a vstup obsahuje aj „takmer surebety“ (zisk -1,5…0 %). Teraz vracia len zisk ≥ MIN_PROFIT
  + poistka pri odosielaní (skupina bez surebetu nad minimom sa nepošle). Test v tests.py.
- **9. 11. 2026 11:10: meranie po 4030c6f (10:15–11:09)** – kolo blízkych líg 12–18 s + 3 s (predtým +30 s), zoznam Bet365 každých
  ~65 s, využitie 52/60 req/min. ALE: vek kurzov Bet365 sa NEzlepšil (medián 17 min vs. 15 min o 10:05) – vek je čas obnovy
  v PulseScore, častejšie sťahovanie ho neskráti, len skôr zachytí ich zmenu. 429: 39 za 53 min (predtým ~15/h) – aj bez prekrývania.
  Vetva `fix/b365-429`: medzera medzi requestami `BET365_MIN_GAP_SEC=1.25` (bolo 1,05).


- **9. 11. 2026: audit vetvy `codex/hybrid-fortuna-tipsport`, rozšírenie 1.16.1.** Čas zachytenia sa prenáša až do ingest;
  starší upload neprepíše novší, zámok chráni súbežné zápisy aj flush. PS pozorované uzavretie odstraňuje aj pri neúplnom kole;
  izolované chybné riadky nezhodia dávku. Fortuna novší zamknutý trh nesmie obnoviť starý otvorený detail. Filtrujú sa neplatné ceny,
  hybrid odstráni staré duplicity pred kontrolou veku. Detaily sa zoradia podľa veku/intervalu, aby sa dostali aj za prvých 60 ID;
  po 403/429 sa preverí blokovanie aj po čakaní. 37 regresných testov + pôvodná sada + demo + tri JS sady prešli.
  Ochrana času potrebuje aj nové rozšírenie; staršie bez captured_at stále používajú čas prijatia. Report: docs/audit-hybridu-2026-11-09.md.
  Žiadne nasadenie/main; nepreberá sa celý experiment 1.14.0, produkčné zrýchlenie zatiaľ nemerané.
- **9. 11. 2026 14:35: neoverené Bet365 tipy s ⚠️ (vetva `feature/neovereny-s-varovanim`)** – od 11:03 žiadny tip do Telegramu;
  5–7 tipov za 10 min zastavil filter „neoverený Bet365“ (tenis/volejbal/hokej bez ostrej referencie alebo bez času kurzu – predtým
  ich zachránilo overenie detailom, to je od 10:15 vypnuté). Používateľ: „kľudne nech posiela aj neoverené, overím si ich sám“.
  `BET365_SEND_UNVERIFIED=1`: ide s poznámkou „⚠️ Bet365 kurz neoverený“. Ostatné filtre (vek, mimo trhu, starý zápas) platia.
  Súhrn „Za 10 min“ počítal aj tiché tipy ako „do Telegramu“ – teraz „do Telegramu X (+ tiché Y)“.
  Tipsport pomalší cez deň (medián 82 s vs. 19 s v noci): scanner sťahuje každý šport TipsportCZ z PulseScore každých ~15 s,
  vek je čas obnovy v PulseScore (cez deň viac zápasov).

## Skúšobná vetva Codex – 9. 11. 2026
- `codex/rychlejsi-zber-sk`, rozšírenie 1.14.0: plánovač kontroluje splatné detaily každú sekundu,
  namiesto pauzy celého kola až 120 s. Intervaly zoznamov ponuky a stropy požiadaviek ostávajú zachované.
- Fortuna má spoločnú evidenciu detailov s horúcim aj bežným zoznamom. Rozbehnuté detaily sa zdieľajú,
  čerstvosť sa zapisuje po úspešnej odpovedi; po chybe najmenej 5 s pred opakovaním.
- Upload dávok každých 250 ms; odpoveď overenia Tipsportu spustí upload ihneď, ak iný práve nebeží.
  Zámok uploadu pokrýva aj čítanie nastavení. Po 403/429 sa zastavia aj požiadavky čakajúce na tempo.
- Tipsport ostáva len cielené overenie, Bet365 bez zmien. Zatiaľ iba lokálne testy/simulácia,
  účinok na živých dátach treba zmerať v Chrome.
- **9. 11. 2026 ~15:30: zlúčené do `main` ako rozšírenie 1.17.0** (používateľ: PR sú overené, pushnúť na main).
  Spojené s 1.16.1: hybrid (`needsChrome`), Fortuna 7 dní (blízke ≤ 32 h / vzdialené), vážené poradie detailov +
  `detailDue`/`fetchDetail` (zdieľané rozbehnuté detaily, čerstvosť od úspechu, retry ≥ 5 s). Kolo beží každú 1 s, preto
  prehľad blízkych zápasov Fortuny ide cez `due("fortuna-overview", listMs())`, `fDetail` zrušené (všetko `lastDetail`).


- **9. 11. 2026 ~15:40: `docs/tipsport-prematch-discovery` zlúčená do `main`** (používateľ: PR overený). Pridáva
  `surebet/tipsport_feed/` (parser/receiver Tipsport LIVE + meranie prematch detailov, testy v `python -m surebet.tests`),
  provider `TipsportSKLive` – **vypnutý** (`TIPSPORT_SK_LIVE=0`, a LIVE je aj tak vypnuté). `book_family`: TipsportCZ a
  TipsportSK sa berú ako jedna stávkovka (nikdy surebet medzi nimi).
- **9. 11. 2026: do Telegramu len od 3 %** (používateľ) – `SEND_MIN_PROFIT=3` (predvolené, panel „Min. zisk na poslanie do Telegramu“).
  `MIN_PROFIT` (1 %) ostáva pre hľadanie, overovanie, históriu a tiché tipy – 1–3 % surebety sú v paneli/histórii, len nejdú von.
  LIVE (`LIVE_MIN_PROFIT`) a 🪙 krypto (`CRYPTO_MIN_PROFIT`) majú vlastné hranice. Návrat: `SEND_MIN_PROFIT=1`.
- **9. 11. 2026: vetva `feature/krypto-stavkovky`** (návrh používateľa) – `CRYPTO_BOOKS` (slugy PulseScore: stake, bcgame,
  melbet, thunderpick, cloudbet, betonline, bovada, 1xbet) sa sťahujú ako ďalšie PulseScore stávkovky (každá vlastný limit 1 req/s,
  Bet365 nespomalí) a porovnávajú sa LEN medzi sebou (`_crypto_scan`): tip s 🪙, voliteľne vlastný bot/chat
  (`TELEGRAM_CRYPTO_TOKEN`/`_CHAT_ID`), filtre Bet365/Tipsport sa nepoužijú, vek kurzu `CRYPTO_MAX_AGE_MIN` (20).
  V hlavnom kanáli sú krypto stávkovky automaticky v SILENT_BOOKS (nezakryjú tip Bet365/Tipsport) a čisto krypto surebet tam nejde.
  Slugy betonline/bovada/1xbet NEoverené na PulseScore (overiť jedným requestom, nie opakovane). Cloudbet ~56 min staré kurzy.
  Vypnuté, kým `CRYPTO_BOOKS` je prázdne.
- **9. 11. 2026: 3 % je spoločná spodná hranica do Telegramu** (používateľ) – prematch, LIVE aj 🪙 krypto. LIVE_MIN_PROFIT a
  CRYPTO_MIN_PROFIT predvolene 3; hodnoty v .env nižšie ako `SEND_MIN_PROFIT` sa pri posielaní ignorujú (max). Tiché tipy od MIN_PROFIT.
  V ten istý deň zlúčené do main: fix/tiche-tipy-kluc, fix/surebet-ina-kombinacia, fix/telegram-sprava, fix/pamat-cache,
  feature/krypto-stavkovky (vypnuté, kým CRYPTO_BOOKS prázdne).
- **9. 11. 2026 ~16:50: `codex/bet365-chrome-hybrid` (pilot Bet365 cez Chrome, rozšírenie 1.18.1) zlúčený do main** – server
  bežal z tejto vetvy (GITHUB_BRANCH v paneli), preto tam chýbali zmeny z main (3 %, opravy, krypto). Používateľ zvolil: všetko do
  main a server späť na `GITHUB_BRANCH=main`. Testy: surebet.tests + 53 unittest + 5 JS sád + demo.
- **9. 11. 2026: vetva `feature/krypto-backtest`** (používateľ: záloha, keby centralizované stávkovky dali ban – zistiť
  najčastejšie kombinácie krypto stávkoviek pri 3 %). `surebet/crypto_backtest.py`: každý sken `find_all` = VŠETKY kombinácie
  CRYPTO_BOOKS (nie len najlepšia) so ziskom ≥ max(CRYPTO_MIN_PROFIT, SEND_MIN_PROFIT); `Observer` po zmiznutí zapíše riadok do
  `crypto_backtest.jsonl` (first/last/duration/max_profit/scans/books). Report: `python -m surebet.crypto_backtest [--min-trvanie=60]`
  alebo panel GET `/api/crypto-report?min=60`. `CRYPTO_SEND=0` (predvolené) = len zber, nič do Telegramu.
  PulseScore 404 (zlý slug stávkovky/šport) -> šport vynechaný 1 h (nespamuje log). Historické kurzy nemáme – backtest = zber od zapnutia.
  Používateľ 9. 11.: zber zatiaľ LOKÁLNE na jeho Macu, nie na serveri – `krypto-zber.command` (dvojklik; opýta sa na PULSESCORE_KEY
  do .env, vytvorí venv, `caffeinate`) spúšťa `python -m surebet.crypto_collect`: bcgame, melbet, thunderpick, cloudbet, 1xbet,
  betonline, bovada (CRYPTO_COLLECT_BOOKS). **Stake predvolene NIE** – server ho sťahuje rovnakým kľúčom, súbežne = 429 obom.
  Snímky kurzov `crypto_snapshots/*.json.gz` každých 15 min (prepočet s inou hranicou). Žiadny scraping stránok (Cloudflare/geoblok).
- **9. 11. 2026 ~17:45: server znova prepnutý na inú vetvu (`codex/bet365-auto`, rozšírenie 1.19.0)** – tá nemala krypto backtest.
  Zlúčená do main, server späť na `GITHUB_BRANCH=main`. **Pravidlo: na server ide len `main`**; experimentálne vetvy najprv zlúčiť
  do main (inak sa navzájom prepisujú zmeny dvoch ľudí/agentov).
- **9. 11. 2026 21:15: vetva `fix/krypto-ah`** – backtest 3,5 h: 763 z 831 krypto surebetov boli ázijské handicapy s Cloudbetom
  (~25 %, vydržali 20+ min = systematická chyba, nie starý kurz). Cloudbet posiela rebrík AH čiar z pohľadu DOMÁCICH pre oba výbery
  (dokumentácia Cloudbet), ale rebrík vynútil `home_view=False` -> čiary hostí sa otočili. `HOME_VIEW_BOOKS={"Cloudbet"}`.
  Overené na živom zázname 9. 11. (Puckchamp–Zero Tenacity): Cloudbet HOME -1.5 @5.05 / AWAY -1.5 @1.10 = Stake PuckChamp -1.5 @5.8 /
  Zero Tenacity +1.5 @1.1 -> čiara hostí je z pohľadu domácich. Používateľ: NEobmedzovať zisk stropom (neobjektívne), opraviť príčinu.
- **9. 11. 2026: vetva `feature/data-tap` – ZÁZNAM DÁT na backtest vetiev bez prepínania servera** (používateľ: server, bot aj
  backtest naraz). `surebet/tap.py`: PulseScoreBook ukladá surové strany API pre `TAP_BOOKS` (predvolene CRYPTO_BOOKS) do
  `tap/<kniha>/*.json.gz` raz za `TAP_EVERY_SEC` (300 s), uchováva `TAP_KEEP_HOURS` (24 h). Panel: GET `/api/tap` (prehľad),
  `/api/tap.zip?hours=6` (stiahnutie). Prehratie kódom ľubovoľnej vetvy: `python -m surebet.replay tap.zip [--min=3 --max=15]`.
  Server sa zvonku dá dosiahnuť len cez prehliadač používateľa (z cloudu/VM nie) – zip sa sťahuje cez panel.
  Panel **/backtest** (tlačidlo 🧪 Backtest): zadáš vetvu -> server stiahne jej kód z GitHubu do `backtests/<vetva>/code`
  a spustí `surebet.replay` nad `tap/` (subprocess, max 2 naraz, 30 min timeout). Bot ostáva na main. Vetva musí byť
  pushnutá a obsahovať `surebet/replay.py`. `surebet/backtest_runner.py`.
- **9. 11. 2026 22:00: vetva `fix/b365-mimo-trhu-varovanie`** – používateľ ručne overil, že zastavený tip (Mijas – Real Jaén, Bet365 5.0
  = +5,3 % nad Pinnacle) mal reálny kurz. Filter „Bet365 mimo trhu“ už pri 3–10 % (ostré Pinnacle/Betfair/Stake) a 8–15 % (mäkké)
  NEzastaví, len pridá ⚠️ „Bet365 nad trhom … over na Bet365“. Zastaví až nad `BET365_OFFMARKET_BLOCK_PCT` (10) /
  `BET365_OFFMARKET_SOFT_BLOCK_PCT` (15) a starý celý zápas (`BET365_EVENT_STALE_PCT`). Bet365 nie je v zázname dát (tap) –
  overenie naživo cez ⚠️ tipy, ktoré používateľ kontroluje.
  Doplnok 9. 11. 22:10: bez ostrej referencie (Pinnacle/Betfair/Stake) sa tip NIKDY nezahodí, len ⚠️
  (`BET365_OFFMARKET_SOFT_BLOCK_PCT=0`) – Barrientos/Gomez štvorhra: Bet365 3.75 vs. mäkký férový 2.83 (+32,5 %), používateľ ho chce.
- **9. 11. 2026 23:00: vetva `fix/krypto-dalsie` (nad fix/krypto-ah)** – rozbor záznamu dát (1 h, 7 krypto stávkoviek):
  (1) **Cloudbet dvojitá šanca zamrznutá** (Maldonado–Nacional: 1X2 4.8/4.05/1.49, X2 1.41 vs. férový ~1.23) -> 6 falošných 10–13 %
  „1 vs X2“. Oprava `drop_stale_dc`: dc nad 5 % nad férovou cenou z vlastného 1X2 tej istej stávkovky sa zahodí (všetky PS knihy).
  (2) **Virtuálny futbal zle párovaný** (FIFA/eFootball „Real Madrid (pimchik)“, zápasy každých ~10 min, prehodené strany,
  iní hráči rovnakého klubu, eSim ligy bez hráčov) -> falošné 8–21 %. Oprava v `same_event`: esport čas ≤ 3 min, hráč v zátvorke
  musí sedieť, hráčsky zápas sa nespojí so zápasom bez hráča. Po opravách z 21 (main) ostal 1 surebet ≥ 3 %: Boyer/Nijboer štvorhra
  BC.Game 2.6 vs. Thunderpick 1.9 (+9,8 %) – reálne rozdielne trhy (BC.Game aj Tipsport 2.6, Thunderpick 1.81), nie chyba kódu.
  Záznam po 5 min nezachytí krátke surebety – zvážiť TAP_EVERY_SEC=60.
- **9. 11. 2026 23:40: `fix/krypto-dalsie` (+ fix/krypto-ah, bez stropu zisku) zlúčené do main** na pokyn používateľa po kontrole.
  Doladené pred zlúčením: (a) esport 3-min/hráčske pravidlo len pre virtuálny futbal (zátvorky), bežný esport CS2/Dota po starom;
  (b) `drop_stale_dc` len pre dvojitú šancu s favoritom (férovo < 2.0) nad +5 % a nemožné ceny (dc > kurz jednej z jej nôh) –
  pri dvoch outsideroch (Bovada Guinea X2 4.8) stávkovky maržu rozkladajú inak. Záznam 1 h: zahodené dc len 5/1767 (všetky chybné).
  Cloudbet AH z pohľadu domácich overené na 8 848/8 848 trhoch (73 výnimiek = čiara 0, nepoužíva sa).
  Codex handoff: docs/claude-handoff-2026-11-09.md (rozšírenie 1.20.x beží na Miroslavovom Macu /Users/richdotcom/...).
- **10. 11. 2026: vetva `fix/zisk-po-zaokruhleni`** – zisk v % sa počítal pre presné vklady, ale správa ukazuje vklady na celé eurá
  -> % nesedelo s € (Cordova – Dillon 5,19 % vs. +4,26 €; Bidan – Nara 3,66 % vs. reálne 2,73 % prešlo filtrom 3 %). Za 48 h
  33 tipov: priemerne o 0,54 p.b. nadsadené, 6 tipov reálne pod 3 %. `calc_stakes` vracia zisk pre ZAOKRÚHLENÉ vklady
  (bez round_to ostáva teoretický). Filtre (3 %, opätovné poslanie) teda pracujú s reálnym ziskom.
  Test krypto 60 s (`test/krypto-60s` od 9:19): 429 ~155/h (~11 %) vs. 280–306 (~20–34 %), úspešných Bet365 requestov ~2×.
- **10. 11. 2026: vetva `fix/b365-429-medzera`** – rozbor 429: od reštartu 9. 11. 23:20 do 7:40 2 324× 429 (~270/h, aj v noci keď
  Miroslavov Chrome/Codex nebežal) pri využití len 14–25 z 60 req/min -> príčina pravdepodobne vlastné tempo: medzera 1,25 s sa
  rátala od ZAČIATKU requestu, veľké ligy (8–15 MB) sa sťahujú sekundy, ďalší request išiel hneď po konci predchádzajúceho.
  Oprava: `RateLimiter.done` – medzera od KONCA (`BET365_GAP_FROM_END=1`, návrat 0). Meranie: log „Bet365 PulseScore za 10 min:
  N requestov, X× 429 (Y %), priemer s/request; podľa druhu“ + state `b365_budget.pulsescore_10min`. Porovnať 429/h pred a po.
- **10. 11. 2026: test 429** – vetva `fix/b365-429-medzera` (medzera od konca requestu) 1 h na serveri: 306× 429/h vs. 280 na main,
  ~34 % requestov Bet365, vek Bet365 bez zlepšenia -> NEpomohlo, `BET365_GAP_FROM_END` predvolene 0 (meranie 429 ostáva).
  Vetva `test/krypto-60s` (= tá vetva + fix/duplicitne-tipy-2): krypto stávkovky mimo PULSESCORE_BOOKS vlastným tempom
  `CRYPTO_INTERVAL_SEC=60` (predtým 2 s spolu s Pinnacle/Orbit/Stake). Hypotéza: celkové zaťaženie kľúča (prvé 429 o 17:39
  hneď po zapnutí krypto zberu). Porovnať 429/h.
- **10. 11. 2026 11:20: KRITICKÁ CHYBA opravená (`fix/fair-price-keyerror`)** – `_fair_price` pre dvojtip mimo futbalu (hokej…),
  keď ostrá stávkovka nemá remízu v 1X2 -> `KeyError: 'draw'` -> padol CELÝ `scan_once` („Skenovanie zlyhalo“), server
  ~10:48–11:12 neskenoval a neposielal tipy (state.json starý 25 min). Chyba z 8. 11., spustili ju konkrétne dáta.
  Oprava + poistka `_safe()`: pomocné kontroly (_b365_at_fair, _b365_off_market_info, _b365_fair_info) pri chybe vrátia
  default a zalogujú (raz za 10 min) namiesto pádu skenu. Panel zdravie: „Chyby v logu“ sleduj.

- **10. 11. 2026: vetva `fix/zberac-stabilita`** – test stability zberača `node extension/test-stability.mjs` (bez Chrome). Našiel 2 chyby v `inject.js`:
  (1) `getJ` nemal časový limit – zaseknutá požiadavka zastavila celé kolo aj horúcu slučku a detail zápasu ostal navždy „rozbehnutý“
  (zber sa „sám zastavil“); teraz limit 20 s cez `sleep` (tiky z pozadia, funguje aj v skrytej karte) + AbortController.
  (2) blokovanie 403/429 (30 min) bolo len v pamäti stránky – reload karty (každých 15 min) ho vynuloval a zber hneď znova narazil
  na blok; teraz v localStorage (`__surebet_blocked_until`). Mac (1.20.7) mal vlastný 30 s limit, na GitHube nebol. `python -m surebet.tests`
  padá na `High FC` (tests.py:541) už na main – nesúvisí.

- **10. 11. 2026: vetva `feature/nike-dnb-set1` (nad main 0908246)** – (1) Niké „Stávka bez remízy“ -> kľúč `dnb`, arbitráž LEN `dnb_home` (DNB domáci vs. dvojtip X2) a `dnb_away` (vs. 1X); zisk je zaručené minimum ako pri dvoch
  výsledkoch, pri remíze je zisk vyšší; DNB sa nepáruje sám so sebou. (2) Tenis `set1_h2h` – víťaz 1. setu z Niké („1.set“, len výber s menami hráčov) a z PulseScore
  Fortuna/DOXX (`SET_WINNER`, FIRST_SET). (3) Niké: prvých 60 hľadaných zápasov každých 20 s (bolo 30 s). Góly domácich/hostí `home_/away_totals` sú už v main.
  Európsky handicap Niké (3-cestný) používateľ zamietol. Tipsport rozšírenie: strop 5/s, po 403/429 ×0.75 (localStorage), server 120/min, 25 na sken; 10. 11. ~15:40 Tipsport karta dostala blok (30 min).

- **10. 11. 2026 ~18:00: vetva `feature/bet365-samostatny` (rozšírenie 1.21.0) – Bet365 cez Chrome nezávisle od PulseScore.**
  Príčina „Bet365 nejde“: PS Bet365 62 % 429 -> plán automatu 0 cieľov (automat bol len doplnok PS). Nové: automat číta ZOZNAMY
  zápasov (1/X/2; `BET365_CHROME_LISTS=J99,J1,J3,J8,J15,J5,J17,J13,J12`, E<číslo> = stránka ligy), server ich berie ako zdroj
  Bet365 do párovania (`bet365_chrome.list_events`, `prefer_lists`: čerstvé PS má prednosť, inak novší). Detail smie doplniť trhy aj bez PS
  (`BET365_CHROME_STANDALONE=1`), zapamätané ID `ingest/bet365_known.json`. **Zbalené ligy v prehľade NErozbaľovať** – Bet365 po pár
  kliknutiach zoznam zhodí (ochrana); pokrytie = prvých 5 líg oblasti + stránky líg (E). Kód obdobia `BET365_LIST_PERIOD=2002` sa môže
  cez víkend zmeniť. Podrobnosti `docs/bet365-auto.md`. Na Macu je rozšírenie 1.20.7 s neodoslanými zmenami Codexu (background.js,
  content.js, popup) – pri nahrávaní na Mac meniť len `bet365-dom.js`, `bet365-runner.js`, `inject.js`, verziu v manifeste.
  Mac `inject.js` mal 10. 11. 17:30 stále Tipsport 2/s (návrat na 1/s sa tam nedostal).

- **10. 11. 2026 ~22:00: vetva `feature/b365-volejbal` (nad `feature/b365-tenis-zoznamy`, rozšírenie 1.25.0)** – volejbal
  Hyundai Hillstate – GS Caltex: tip s Bet365 1.80 (PulseScore), na stránke 1.66 (reálny surebet ~0,3 %). Používateľ: „mame scrapper,
  tak preco to nejde cez neho“. Overenie Bet365 v Chrome pred odoslaním (BET365_WEB_VERIFY) doteraz len futbal + tenis; teraz aj
  volejbal víťaz zápasu: adresa `#/AC/B91/C<súťaž>/D19/E<zápas>/F19/` (z odkazu PulseScore), karta „Game Lines“ (stĺpec popisov +
  stĺpec každého tímu, víťaz = prvá bunka bez čiary). `bet365_chrome.route_sport`, `_WINNER_ROUTES`. Sety/body volejbalu zatiaľ nie.
  Na vetve je aj tenis zo zoznamov (T101…) a úprava správy pri poklese zisku. Naživo NEoverené – čaká na „daj do main a nasaď“.
- **10. 11. 2026 ~22:30: tenis Bet365 zo stránok TURNAJOV (vetva `fix/b365-tenis-sutaze`, rozšírenie 1.26.0)** – prehľad okruhu
  „Next 24 Hours“ (`…/G83/J101/Q1/F^24/`) v prihlásenom Chrome používateľa ukazoval pri KAŽDOM okruhu len prvý turnaj (ATP Štokholm),
  aj po kliknutí na záložku ITF -> 7 zoznamov = tých istých 6 zápasov. Teraz `T<číslo turnaja>` = stránka turnaja
  `#/AC/B13/C1/D1002/E<turnaj>/F1/G83/` (číslo = C<…> z odkazu PulseScore na zápas); `bet365_chrome.tennis_comps` vyberie turnaje
  so zápasom do 24 h, najbližšie prvé, najviac `BET365_TENNIS_COMPS` (16; 0 = vypnuté; `BET365_TENNIS_LISTS` zrušené).
  Čítač: turnaj z hlavičky, dátum = posledný nadpis dňa pred riadkom („Str 11 nov - 1. kolo“). Poistka `staleList`: riadky
  predošlého zoznamu pod novou adresou sa nečítajú (po 6 s jeden reload). Overené čítačom na živej stránke M15 Antalya (7 zápasov).
- **10. 11. 2026 ~22:30: prehliadka kódu (vetva `fix/b365-overenie-po-restarte`, NEnasadené – čaká na pokyn):**
  (1) tip odišiel neoverený pri reštarte (panel chvíľu neprijímal hlásenia rozšírenia -> „automat nebeží“): teraz čaká na automat
  `BET365_RUNNER_GRACE_SEC` (120), ak bežal v posledných 15 min alebo scanner práve štartoval. (2) OPAKOVANÉ TIPY: „už odoslané?“
  sa rozhodovalo so ziskom pred overením v Chrome (starý kurz PS 6,2 %), do pamäte sa ukladal zisk po overení (3,5 %) -> každé kolo
  „zlepšenie“ -> znova. `_resend_decision` sa volá aj po overení. (3) PulseScore Bet365 429: 4 pokusy po 2/4/6 s aj do pozastaveného
  kľúča; teraz po 2× 429 za sebou pauza `BET365_429_COOLDOWN_SEC` (60) a request sa vzdá, Retry-After má prednosť, hlavičky limitu
  raz za 10 min v logu („Bet365 429 hlavičky“). Návrat: 0. 429 pri Bet365: obed ~15 %, od ~15:14 ~50 % (15:00 zapnuté MARKETS=fr,it,
  22:23 vypnuté – používateľ: „odstráň Francúzsko a Taliansko“). `surebet/bet365_pulsescore.py` (mimo providers/) je starý nepoužívaný duplikát.
- **10. 11. 2026 ~22:45: vetva `chore/rozsirenie-z-macu` – rozšírenie z Macu (1.26.0) v repozitári.** Na Macu boli `background.js`, `content.js`,
  `popup.js`, `popup.html` pred týmto novšie než na GitHube: (a) obnova kariet zberačov cez budík v `background.js` (`refreshCollectorTabs`,
  content.js sa sám už nereloaduje, len odpovedá na `refresh-status`; popup ukazuje „Stav kariet“), (b) `reviveOrphans` (karta, ktorej skript
  neodpovedá, sa obnoví, max. 1×/10 min), (c) `keepCollectorsAwake` (chrome.debugger: karty Fortuna/Niké/DOXXbet/Tipsport sa nezmrazia na pozadí).
  Testy upravené: atrapy v test-audit/heartbeat/tests majú setTimeout a viac poslucháčov správ; v test-stability dva testy
  „content.js reload po 15 min“ nahradené testami nového správania. Logika budíka v background.js nemá samostatný test.
  Pri nahrávaní nového rozšírenia na Mac nikdy neprepisovať tieto štyri súbory starou verziou z `main`.

- **10. 11. 2026 ~23:50: vetva `feature/bet365-cdp` – samostatný Bet365 automat cez ladiaci port Chrome (`tools/bet365-cdp`, Node 22 bez knižníc).**
  Používateľ: „nechávam ti voľnú ruku“ (inšpirácia: kamarátov scraper cez debug Chrome + puppeteer). Dve vlastné okná v Chrome s vlastným
  profilom (`~/surebet/bet365-profil`): karta 1 overenia tipov + detaily, karta 2 zoznamy. Číta tou istou čítačkou `extension/bet365-dom.js`,
  posiela na `/api/ingest`. Server: hlásenie `source: "cdp"` -> `ingest/diagnostics/cdp.json`, `runner_alive` berie rozšírenie alebo cdp,
  kým cdp beží, rozšírenie dostane `bet365.enabled=false` (automat v rozšírení čaká; po vypnutí programu sa do 30 s vráti).
  Bez skrývania automatizácie, pri blokácii STOP, tempo 1 stránka / 4 s na kartu. Testy: `node tools/bet365-cdp/test.mjs`,
  `node tools/bet365-cdp/test-e2e.mjs` (skutočný Chrome + atrapa stránky). **Naživo na Bet365 NEoverené**; podrobnosti `docs/bet365-cdp.md`.
  Na Macu: `/Users/richdotcom/surebet/bet365-automat/bet365-automat.command` (token zadáva používateľ sám, `config.json` nie je v gite).

- **11. 11. 2026 ~01:25: `feature/bet365-cdp` – samostatný automat naživo na Macu (3 karty), NEzlúčené do main.** Zistenia naživo:
  (1) okno automatu musí byť PRIHLÁSENÉ na Bet365 – bez prihlásenia záložka „Ázijské stávky“ píše „Tento obsah sa nedá zobraziť“ a časť
  zápasov „stránka nie je k dispozícii“ (preto mal aj starý automat ~50 % vynechaných). Pauza na prihlásenie: `pause.txt` = 1 (max 15 min).
  (2) Malé okno (500×288) = Bet365 nevykreslí kurzy -> `Emulation.setDeviceMetricsOverride` 1100×1500. (3) Ázijský handicap: jedna
  stránka (I1) + klik na záložku „Ázijské stávky/Asian Lines“ a nadpis alternatívnych čiar (I3 je správne, ale druhé načítanie netreba);
  zápas ~3,4 s. (4) Čo Bet365 nemá (zápas / AH), sa 30–120 min neskúša (`Planner.gone/noAsian`). (5) Čítačka `bet365-dom.js`:
  góly nad/pod ako tabuľka (čiara je `.rrd-1d`, staré `.rrd-5d/.rrd-d09` už nesedeli -> góly sa z detailu NEčítali), všetky .5 čiary
  z „Alternatívne stávky - Celkový počet gólov“, `btts` (Obidva tímy skórujú), `dnb` (Stávka bez remízy), `dc` (kód je, ale Dvojitá šanca
  je na stránke zbalená a po kliknutí sa kurzy načítavajú > 5 s alebo vôbec -> rozbaľovanie vypnuté, `d.expand`). Server: `validate`
  prijme btts/dnb/dc a až 60 trhov; `BET365_CHROME_EXTRA_MARKETS=1` – trh, ktorý PS nemá, sa doplní z Chrome pri zápase nájdenom podľa
  ID z PS (návrat 0). Automat používa vlastnú kópiu čítačky `bet365-automat/bet365-dom.js` (rozšírenie na Macu nezmenené).
  Diagnostika: `visits.log` (každá návšteva: čas, výsledok), `shots/` (obrázok nedostupnej stránky, max 12). Samoobnova pri zmene súborov.
  `BET365_CHROME_MAX_AGE_SEC=300` (bolo pevných 120 s): cena z Chrome platí pri hľadaní 5 min – kolo automatu cez ~215 zápasov trvá ~5 min,
  pri 120 s bolo naraz čerstvých len ~32 zápasov. Nedostupný zoznam (skončený turnaj) sa skúša až o 10 min.
  Meranie 00:55: 84 stránok / 151 s, 1 vynechaná (predtým 96 / 6 min, 55 vynechaných).

- **11. 11. 2026 ~02:00: vetva `feature/bet365-cdp` – ZOZNAMY Bet365 aj pre ďalšie trhy (NEnasadené na server, automat na Macu už áno).**
  Nad zoznamom (J/E) sú záložky trhov; po kliknutí sa zmení kód G v adrese: G40 = 1/X/2, **G981 = Celkový počet gólov (Nad/Pod, čiara
  skupiny 2.5), G10150 = Obidva tímy skórujú, G10114 = Dvojitá šanca (stĺpce 1X / X2 / 12)**. Priama adresa s iným G ako 40 väčšinou vráti
  „stránka nie je k dispozícii“ -> automat načíta G40 a trhy prepína KLIKOM na záložku (`visitList`, `LIST_TABS`), každý trh odošle zvlášť.
  Bet365 tieto trhy v prehľade ponúka len pre časť zápasov (inak „Tento obsah sa nedá zobraziť“ -> hneď ďalší trh); 11. 11. v noci počas
  reprezentačnej prestávky: J5 37 zápasov 1/X/2, góly len 3. Čítačka: `listMarket(url)`, riadok má `key` (totals_2.5 / btts / dc), dáta `market`.
  Server: `list_parts(url, True)`, `list_market`, `list_fragment(lid, period, market)`, `validate_list` (trh v dátach musí sedieť s adresou),
  `list_events` spája trhy jedného zápasu, `prefer_lists` pre všetky trhy. Automat 4 karty (`tabs` v config.json, 2–4): fast = overenia + detaily,
  lists = zoznamy, detail3 = zoznamy + detaily, detail4 = detaily. Jazyk obsahu stránky sa medzi načítaniami mení (SK/EN) – čítačka pozná oba.
  Používateľ 11. 11. 01:41: „takýto scraper chcem aj na Niké“ – zatiaľ nezačaté (Niké zbiera rozšírenie z ich dát; zistiť, čo chýba).

- **11. 11. 2026 ~13:00: samostatný automat presunutý na Windows PC (`C:\Users\miros\surebet\bet365-automat`), vetva `claude/gracious-brown-9hnoyv`.**
  (1) Zoznamy J sa od rána nenačítali ani raz („zoznam sa nenačítal“): Bet365 zmenil na stránke zoznamu triedy (tím `.ycl-4e3329`,
  čas `.ycl-0eff40`, cena `.rgl-f8e95e`) aj rozloženie (nadpis ligy -> riadok dňa „Str 11 nov“ + 1 X 2 -> zápasy). `bet365-dom.js`
  (záložná vetva `readList`) pozná staré aj nové triedy, ligu berie z nadpisu nad dňom, riadok nepohltí hlavičku skupiny s jediným zápasom.
  Overené naživo: J1 7/7 1X2 aj góly, J12 11/11. Zoznam NIE JE orezaný obrazovkou – chýbajúce zápasy sú zbalené ligy (nerozbaľovať).
  Góly / obidva skórujú / dvojitá šanca Bet365 pri mnohých zoznamoch neponúka („Tento obsah sa nedá zobraziť“).
  (2) Windows: prekryté okná Chrome mali prioritu „Idle“ -> stránky 11–43 s, všetky karty naraz padali na čas (vyzeralo to ako blokácia,
  nebola). Prepínače v `bet365-automat.ps1`, podrobnosti `docs/bet365-cdp.md`. Po reštarte Chrome medián 6,4 s (bolo 11,6 s).
  (3) Ázijský handicap: hlavná čiara býva celá/štvrťová (nečíta sa), alternatívny trh sa po kliknutí automatu nevykreslí (klik skriptom
  aj myšou, opakovane, bez emulácie veľkosti – nič; človeku sa otvorí; odpoveď `matchbettingcontentapi/partial` čiary obsahuje).
  Používateľ aj pravidlá: neobchádzať, dáta zo sieťovej odpovede nebrať. Na PC `"alt_ah": false` v config.json. AH tak vychádza len ~15–20 %.
  (4) Reštart Chrome automatu odhlási Bet365 (prihlásenie robí len používateľ; skript s heslom odmietnutý).
- **11. 11. 2026 ~13:30: samostatný automat – dlhodobý beh (vetva `claude/gracious-brown-9hnoyv`).** (1) Pamäť: okná rástli ~250 MB/min
  (plné načítanie stránky pri každej návšteve, Chrome neupratuje) -> `Tab.gc` po každých 5 návštevách (`gc_every`) + výmena karty za novú
  každých 45 min (`recycle_min`). (2) Presnosť: Bet365 po načítaní ukáže najprv starší uložený kurz, živý príde o 0,2–0,5 s -> čakanie
  `SETTLE_SEC` 1,2 s po prvom zobrazení (predtým mohol odísť prvý, starý obraz). (3) Windows: pád Chrome -> kód 76 -> spúšťač ho spustí znova.
  (4) Procesor ~3 jadrá pri 4 oknách; hlavná páka (prechod za # bez plného načítania, 2,1 s vs. 9,3 s) je popísaná v `docs/bet365-cdp.md`,
  ale NEzapnutá – najprv overiť, že dlho žijúca stránka dostáva živé zmeny kurzov. Používateľ: skript s heslom na Bet365 NIE.
- **11. 11. 2026 ~13:50: prechod za # bez plného načítania ZAMIETNUTÝ, `SETTLE_SEC` potvrdený.** Vzorka 24 zápasov: prechod 2,4 s vs. 10,5 s,
  ale pri 9 z 24 starý kurz 1/X/2, ktorý sa neaktualizoval (ostatné trhy sedeli) -> nepoužívať. Ten istý starý obraz 1/X/2 ukáže najprv aj
  plne načítaná stránka: v ostrej prevádzke pri ~36 % návštev prišla počas čakania 1,2 s zmena cien (`t.ups` >= 2 vo visits.log; časť z toho
  je odoslanie záložky AH). Pred touto opravou teda automat pri približne tretine zápasov posielal starší kurz 1/X/2 ako čerstvý.
  Teplo/procesor (4 okná ~3 jadrá) ostáva; zníži ho len menej okien (`tabs`) alebo pomalšie tempo (`min_gap_sec`).
- **11. 11. 2026 ~14:30: záložka ázijských stávok bez zbytočného čakania + NEPRIHLÁSENÝ automat.** Pri `alt_ah: false` návšteva skončí
  0,6 s po vykreslení hlavného trhu „Ázijský hendikep“, keď čiara nekončí na .5 (`early` vo visits.log); návšteva so záložkou 7,7 s -> 5,5 s.
  Po reštarte Chrome (12:25) je okno automatu ODHLÁSENÉ: za 7 min 75 rôznych zápasov „stránka už nie je k dispozícii“ (ráno prihlásený:
  1 z 358) a každý taký zápas ide na server ako `bet365-unavailable-v1` (tip s ním sa nepošle). Prihlásenie robí len používateľ.
  Pamäť „gone/noAsian“ je len v pamäti programu – po každom reštarte programu sa všetky nedostupné zápasy skúsia raz znova.
- **11. 11. 2026 ~15:00: ázijský handicap – alternatívne čiary sa otvárajú klávesom Enter.** Kliknutie (skriptom aj myšou) dáta načítalo,
  ale trh ostal zavretý; nadpis je tlačidlo (`role=button`) a Enter ho otvorí hneď. Stránka nadpisu dá zameranie (`altFocus`), automat pošle
  jeden Enter (`Tab.key`). Naživo: AH prečítaný pri 31 zo 68 zápasov (46 %, predtým 16 %), väčšinou 4 čiary (.5). Zvyšok: Bet365 záložku
  neponúka („Tento obsah sa nedá zobraziť“) alebo zápas alternatívne čiary nemá. `alt_ah` je na PC znova zapnuté (predvolené).
  Keď alternatívny trh na záložke nie je a hlavná čiara nekončí na .5, návšteva skončí 0,6 s po vykreslení (nie po 6 s).
- **11. 11. 2026 ~15:30: alternatívny AH je NESTÁLY – automat sa prispôsobuje (`altStat`).** Enter na nadpise otvoril trh len 14:50:57–14:52:41
  (21 z 23 návštev na všetkých kartách, 4 čiary), potom už nie – bez zmeny u nás; v zlom stave klik aj Enter dajú prázdnu kartičku
  (13–15 prázdnych stĺpcov). Vylúčené: popredie okna, emulácia, spôsob vytvorenia karty, umelé udalosti klávesnice (nefungujú vôbec).
  Príčina neznáma (stav na strane stránky Bet365). Po 8 neúspechoch za sebou sa Enter skúša len pri každej 15. návšteve, prvý úspech ho
  zapne naplno. Zoznamy overené: 1/X/2 v zozname = živý kurz na stránke zápasu (8 z 8). Skúšobné karty cez `/json/new` sa otvárajú
  v oknách automatu a rušia ho – na pokusy `newWindowTab(base, true)`.
- **11. 11. 2026 ~18:30: NEZÁVISLÝ ZBERAČ (`"standalone": true`) + OKLIEŠTENÝ OBSAH Bet365 (vetva `claude/gracious-brown-9hnoyv`, na PC beží).**
  Používateľ: „neriadime sa serverom, robíme vlastný zberač“. `StandalonePlanner` v `core.mjs`: ligy/turnaje si automat zistí sám z katalógov
  (`#/AS/B1/K^5/` futbal ~214 líg, `#/AS/B13/K^5/` tenis 84 turnajov), k tomu prehľady 11 oblastí v 2 zobrazeniach (`J<r>`, „12 hodín“ = `/I1/`),
  zápasy (číslo FI, mená, začiatok BC) číta z pamäte načítanej stránky (React `detailsStem`) – bez klikania a bez požiadaviek navyše.
  Zo servera berie len overenia tipov (verify); zoznamy/zápasy servera len pri `"server_targets": true`. Stav v `standalone.json`,
  prehľad v `status.json` (`plan.content` = plný / oklieštený). 3 karty ≈ 25–30 stránok/min.
  **Oklieštený obsah:** od 15:04 Bet365 väčšinu času vracia PRIHLÁSENEJ stránke obsah ako neprihlásenému: požiadavka ide správne
  (`matchbettingcontentapi/coupon?lid=26&zid=0&cid=172`), odpoveď má anglické názvy trhov, pre menšie ligy dĺžku 0 („stránka už nie je
  k dispozícii“, ~25 % našich zápasov) a záložka ázijských stávok je bez obsahu. Plný (slovenský) obsah bol len 14:50–15:03 a 17:54–18:07
  (vtedy 0 nedostupných, AH pri každom zápase). Spúšťač prepnutia NEZNÁMY (nie naše pokusy, nie výmena karty, nie skutočný klik na záložku;
  hlavička ukazuje prihláseného používateľa po celý čas). Toto vysvetľuje aj „nestály“ alternatívny AH a „AH takmer nie“.
  Automat stav rozpoznáva (`foreign`/`native` v `readExpression`, `Planner.note/degraded`): v oklieštenom obsahu NEposiela
  `bet365-unavailable-v1`, zápas skúsi o 5 min (`soft` vo visits.log), nezapisuje „bez AH“, ligu so zápasmi nevyradí; po návrate plného
  obsahu zápisy „nie je“ zmaže a overí hneď. `deg: true` vo visits.log = návšteva v oklieštenom obsahu. Neobchádzame to.
  Nedorobené: hokej/volejbal a ďalšie trhy (dvojitá šanca, 1. polčas, bez remízy) v nezávislom režime; server zoznamy hokej/volejbal nevie.
- **11. 11. 2026 ~22:00: detail zápasu číta 6 druhov trhov (h2h, totals, btts, dnb, dc, ah).** Dvojitá šanca je na detaile zavretá: kliknutie
  ju neotvorí, Enter na nadpise (tlačidlo `.rrb-75`) áno -> `expand` v config.json (predvolene dvojitá šanca), `expandFocus` + `Tab.key`.
  Popis bunky je „Turecko alebo remíza“ (malé r) – čítačka opravená. `t.k` vo visits.log = druhy odoslaných trhov. Plný obsah Bet365
  sa vrátil ~18:50 a držal sa hodiny (120 líg so zápasmi namiesto 72). Góly 1. polčasu sú na záložke „Polčas“ a server ich z Chrome
  neprijíma (`1h_totals_` chýba vo `validate`) – nedorobené. Hokej/volejbal: katalógy `#/AS/B17/K^5/` (32 líg) a `#/AS/B91/K^5/` (63),
  stránka ligy `#/AC/B17/C<súťaž>/D48/E972/F10/` resp. `#/AC/B91/C<súťaž>/D48/E910000/F4/` má na riadok víťaza, celkový počet a hendikep
  (6 cien); detail `#/AC/B<šport>/C<súťaž>/D19/E<číslo>/F19/` (E nie je FI). Server zoznamy hokej/volejbal nepozná – nedorobené.
- **11. 11. 2026 ~22:30: HOKEJ a VOLEJBAL z Chrome (vetva `claude/gracious-brown-9hnoyv`; zberač na PC beží, SERVER NENASADENÝ).**
  Stránka súťaže `#/AC/B17|B91/C<súťaž>/D48/E<n>/F<n>/` = zoznam `H<súťaž>` / `V<súťaž>` (`bet365-list-v1`, šport `icehockey` / `volleyball`):
  v riadku víťaz (bunka bez čiary, prvá = domáci), góly „O 6.5/U 6.5“ (len hokej, kľúč `totals_6.5`, vrátane predĺženia – rovnako ako
  PulseScore „Game Lines“), hendikep sa nečíta; volejbal len víťaz. Riadky nesú vlastný `key`, „obdobie“ zoznamu = `E-F` z adresy.
  Katalógy `#/AS/B17/K^5/`, `#/AS/B91/K^5/` dávajú aj adresu súťaže (`route`). Naživo: 17 súťaží so zápasmi, 84 riadkov za 3 min.
  Server: `test_bet365_lines.py` (na Windows spúšťať `python -X utf8 -m unittest …`, treba `pip install tzdata`). Pozor: `OFF_SPORTS`
  má predvolene `ice-hockey` (hokej vypnutý) a zoznamy platia len `BET365_LIST_MAX_AGE_SEC` (300 s) – pri 3 kartách je kolo dlhšie,
  preto server vidí len časť zoznamov (tenis ~1/3, 1X2 ~1/2). Nedorobené: esport, góly 1. polčasu, ázijský handicap závisí od plného obsahu.
- **11. 11. 2026 02:10: STAV NA KONCI NOCI (používateľ: „dnes končíme, ráno začíname na Windowse“).** `main` = **1a0fb51** nasadené na serveri
  (zoznamy Bet365 s trhmi G981/G10150/G10114, `extra_markets` v `/api/scraper-status` → bet365.lists). Automat na Macu ZASTAVENÝ na žiadosť
  používateľa (`stop.txt` = 1 -> program skončí a súbor vráti na 0; pauza `pause.txt`); beží zas automat v rozšírení. Meranie pred zastavením:
  4 karty, 111 stránok / 2 min, kurzy na stránke do 1,0 s (rovnako ako pri 2–3 kartách); Bet365 na serveri medián veku 153 s (s PulseScore 15–18 min),
  futbal: h2h 684 kurzov, góly 416, dnb 150, btts 36, ah 32, dc 12. Kontrola verzií: 01bb554 mal sken 2,2 s (predtým 0,7 s) – sledovať.
  **Windows:** `tools/bet365-cdp/bet365-automat.bat` (bez diakritiky, CRLF; Chrome z Program Files / LocalAppData, profil
  `%USERPROFILE%\surebet\bet365-profil`, pri prvom spustení počká na prihlásenie) – **na Windows NEskúšané**. Balík = bat + main/core/cdp.mjs +
  `bet365-dom.js` v jednom priečinku; automat má bežať len na jednom počítači naraz.
  **Ďalšie kroky (dohodnuté):** (2) čísla zápasov bez PulseScore – stránka Bet365 je React: prvky riadku zoznamu majú `__reactFiber$…`,
  číslo zápasu hľadať v `memoizedProps` komponentov nad riadkom (`fiber.return`, tag 0); prieskum začatý, nedokončený. (3) zápasy blízko surebetu
  obnovovať každých 30–60 s. Potom hokej/volejbal a otázka Niké (používateľ chce „taký istý scraper“ – najprv zistiť, čo mu pri Niké chýba).
  Nevyriešené: prehľady J13/J15/J17 po polnoci „zoznam nie je dostupný“; Dvojitá šanca v detaile sa nerozbalí; ✅ overenie tipu automatom naživo nevidené.

- **11. 11. 2026 10:35: PulseScore 3,5 h bez dát (06:45–10:30) – vetva `fix/pulsescore-pauza-nabeh`.** Od ~06:45 100 % 429: „Rate limit exceeded
  repeatedly: this key is paused for N s“. `PulseScorePause` (c0dd41c) síce všetky zdroje uspal do konca pauzy, ale zobudili sa VŠETKY v tej istej
  stotine sekundy (log 10:25:03,93–,95: Chance, TipsportCZ, Bet365 hokej) -> hneď ďalšie 429 -> nová pauza ~60 s; slučka bez jediného úspešného
  requestu (Bet365/Tipsport/Chance/Betfair/Pinnacle/Stake zamrznuté, vek 3,6–4 h; chodili len Fortuna/Niké/DOXXbet z rozšírenia). Oprava: po pauze
  rezerva `MARGIN_SEC` 3 s a NÁBEH `RAMP_SEC` 60 s – len jeden request PulseScore naraz s odstupom `RAMP_GAP_SEC` 3 s; pri pauzách tesne za sebou
  (`streak`, do 3 min) násobok až 4×. Ak by 429 trvali aj po oprave, príčina je mimo scannera (iný program na tom istom kľúči / plán PulseScore).

- **11. 11. 2026 10:45: Telegram STÍŠENÝ na žiadosť používateľa („do Telegramu nech sa nič neposiela teraz“).** V paneli `SEND_MIN_PROFIT=99`
  (bolo 3.0; `MAX_PROFIT` je 30, takže neprejde nič – prematch, LIVE ani krypto). Scanner beží ďalej, surebety sú v paneli/histórii.
  **Vrátiť na 3 až keď používateľ povie.** Dôvod: PulseScore je od 06:45 na pláne BASIC (zadarmo, 500 požiadaviek/mesiac) – skončilo skúšobné
  obdobie; z PulseScore nechodí nič (Bet365, Tipsport, Chance, Betfair, Pinnacle, Stake). Používateľ: „ideme pracovať na našich scraperoch“.
  S novými skúšobnými účtami PulseScore nepomáhať (obchádzanie ich podmienok). Oprava `fix/pulsescore-pauza-nabeh` NEnasadená (príčinou bol plán, nie nábeh).

- **11. 11. 2026 12:00: ZBERAČ NIKÉ v automate (`tools/bet365-cdp/nike.mjs`, automat cdp-1.1.0) – naživo na Macu funguje, `main` = 86da6da nasadené.**
  Používateľ: „scraper na Niké taký ako na 365, pôjde na Windows počítač, ktorý beží 24/7“. Program otvorí kartu nike.sk a každú požiadavku
  vykoná stránka (`fetch` cez `Runtime.evaluate` + awaitPromise) – tie isté adresy a to isté orezanie ako `inject.js`, odosiela na `/api/ingest`
  v rovnakom tvare (server bez zmeny; stav pre panel `/__surebet_state` s tab=„automat“, blok `/__surebet_blocked`). Plánuje Node (žiadne brzdené
  časovače karty). `config.json`: `sites` (["bet365","nike"], predvolene oboje; hlásenie „cdp“ sa posiela len pri bet365), `nike_rps` (5, strop 10),
  `nike_round_sec` (10), `nike_hours` (32). Po 403/429: 30 min stop + strop ×0,75, uložené v `nike-state.json`. Viac kariet pri Niké NEpomáha
  (sú to požiadavky na dáta, nie stránky) – rýchlosť = tempo a interval zoznamov. Meranie 11:57 (Mac, 5/s, 10 s): ~2,6 požiadavky/s, 749 zápasov,
  0 chýb. Testy `node tools/bet365-cdp/test-nike.mjs`. Na Macu je skúšobne `sites: ["nike"]` (Bet365 automat tam stojí).
  Server: `wanted.json` už nevyžaduje Tipsport/Bet365 pri zápase (stačia 2 stávkovky) – bez PulseScore by Niké/Fortuna/DOXX nesťahovali detaily.
  Spúšťače otvárajú Bet365 ako úvodnú stránku len keď je v `sites`. Nápad na neskôr: Niké posiela zmeny kurzov cez WebSocket (rozšírenie rámce
  už ukladá cez `save_ws`) – čítať zmeny hneď namiesto opakovaného pýtania.

- **11. 11. 2026 12:15: prieskum WebSocketu Niké (používateľ: „toto urob“) – pre PREMATCH nepoužiteľné, nerobiť.** `wss://push.nike.sk/ws/push`:
  rámce `["id","seq","","S","<kanál>"]` = prihlásenie, `ACK`, `["","P",seq,"<kanál>","<base64 CBOR>"]` = zmena (jsondiffpatch, napr.
  `{d:{id, diff:{selections:{"0":{odds:[1, 6.25]}}}}}`), `H` = tlkot; počiatočný stav `https://push.nike.sk/snapshot?format=v2&path=<kanál>`.
  Stránka zoznamu (`/tipovanie/futbal`) aj úvodná sa prihlásia LEN na `/n1/status/` a `/lw-budget/SK/` – kurzy v zozname si web sám obnovuje
  opakovaným `boxes/search/portal` (~50 s). Kanál s kurzami `/n1/hybrid/overview/<číslo>/` bol vidieť len v karte používateľa (jeden kanál,
  35 správ / 15 min, zrejme live zápas). Odoberať stovky kanálov vlastnými rámcami by bolo nad rámec toho, čo robí web (riziko bloku) – ostáva API.

- **11. 11. 2026 12:12: Niké na Macu zrýchlené na žiadosť používateľa** – v `config.json` na Macu `nike_rps=10`, `nike_round_sec=5` (predvolené v kóde ostáva 5 / 10).
  Meranie: ~7,6 požiadavky/s (627 za 82 s; zoznamy 221, detaily 406), 0 chýb, žiadny blok; pri 5/s a 10 s to bolo ~4,2/s. Na Macu zbiera Niké súčasne
  aj rozšírenie. Bet365 automat teraz vylepšuje INÝ Claude (používateľ 12:10) – `core.mjs` a `bet365-dom.js` nemeniť, balík pre Windows s Bet365 zatiaľ nerobiť.

- **11. 11. 2026 12:40: ZBERAČ TIPSPORTU v automate (`tools/bet365-cdp/tipsport.mjs`, automat cdp-1.2.0, vetva `feature/bet365-cdp`) – na Macu beží, server časť NEnasadená (čaká na „daj do main a nasaď“).**
  Používateľ: „čo ďalej chceme je Tipsport“, „už tam nepodávam tikety“. Neprihlásená karta tipsport.sk v okne automatu, požiadavky vykoná stránka.
  `POST /rest/offer/v2/offer?limit=1000` s telom `{type:"SUPERSPORT", id:<šport>, …}` vráti CELÝ šport v jednej odpovedi (futbal 16, tenis 43, hokej 23,
  volejbal 47; spolu ~1 215 zápasov) – len prvá záložka „Zápas“ (stĺpce 1 / 10 / 0 / 02 / 2); ostatné záložky (góly, handicap…) prídu prázdne a tvar filtra
  sa nepodarilo zistiť -> ďalšie trhy len z detailu `GET /rest/offer/v3/matches/ID`. **Pevný strop 1 požiadavka/s, vždy len jedna naraz** (10. 11. pri 2/s blok),
  viac kariet nepomáha a nepridávať. Poradie: overenie tipu (`/api/ingest-verify`) -> zoznam športu (každých `tipsport_list_sec` 30 s) -> horúce (15 s) ->
  hľadané (prvých 60 po 90 s, ostatné 300 s). 403/429: 30 min stop, tempo ×0,75 (`tipsport-state.json`). `config.json`: `sites` + "tipsport" (predvolene NIE je).
  Server: `URL_RULES` prijme aj `v2/offer` (telo požiadavky = šport -> vlastný súbor), `parse_tipsport` -> zápasy so stávkovkou **TipsportCZ** (origin chrome,
  ref = ID zápasu, odkaz tipsport.sk) – existujúce overenie/overlay/near fungujú bez zmeny; `_tipsport_prefer_web` (zápas z webu nepoužije Tipsport z PulseScore),
  `wanted.tipsport`/`hot.tipsport` (spárované zápasy), `TIPSPORT_WEB_FEED=1` (návrat 0). Testy: `node tools/bet365-cdp/test-tipsport.mjs`,
  `python -m unittest surebet.test_tipsport_web`. Unittesty spúšťať po moduloch (`discover` padá na importoch). Dočasný prieskum `probe()` z main.mjs odstránený.
  Pozn.: podmienky Tipsportu strojový zber zakazujú (`TIPSPORT_COVERAGE_ARCHITECTURE_PLAN.md`) – používateľ riziko pozná; žiadne obchádzanie blokov.
  **11. 11. 12:50: zlúčené do main a nasadené (`main` = f211b4f)** na pokyn používateľa. Naživo: TipsportCZ 1 281 kurzov z 472 zápasov (do 32 h), medián veku 17 s,
  sken 1,2 s, 4 surebety s Tipsportom. Oprava po prvom nasadení: v odpovedi je `id` športu objekt `{"superSportId": 47}`, `inLive: true` znamená „bude aj v live“
  (nie že zápas beží) a volejbal má v hlavičke stĺpec „0“ s prázdnymi výbermi.

- **11. 11. 2026 13:00: ZBERAČ FORTUNY v automate (`tools/bet365-cdp/fortuna.mjs`, automat cdp-1.3.0, vetva `feature/bet365-cdp`, na Macu beží; server bez zmeny).**
  `FortunaCollector extends NikeCollector` (v nike.mjs pribudli prepisovateľné časti: site/label/origin/expr/full/trim/detailPath/opts). Karta ifortuna.sk,
  stránka volá `api.ifortuna.sk/offer` – rovnaké adresy, orezanie a poradie ako `roundFortuna` v rozšírení (zoznam zápasov 60 s, hlavné trhy blízkych každých
  `fortuna_round_sec` 10 s, hľadané 30/60 s, ostatné do 24 h po 2 min, vzdialené 5 min), bez hybridu. `config.json`: `sites` + "fortuna", `fortuna_rps` (5, strop 10),
  `fortuna_hours` (168). Blok: `fortuna-state.json`. Test `node tools/bet365-cdp/test-fortuna.mjs`. Naživo 12:54: 874 zápasov, 0 chýb, 5/s.
  Na Macu `sites: ["nike","tipsport","fortuna"]`; Fortunu zbiera súčasne aj rozšírenie v Chrome používateľa (dvojitá záťaž z jednej adresy).

- **11. 11. 2026 14:00: ZBERAČ DOXXBETU v automate (`tools/bet365-cdp/doxx.mjs`, automat cdp-1.4.0, vetva `feature/bet365-cdp`, na Macu beží od 13:50; server bez zmeny).**
  `DoxxCollector extends NikeCollector`; karta doxxbet.sk, POST `/offer/GetOfferList` (TD, TM) a `/offer/GetOfferEventDetail` – telo požiadavky sa odosiela ako `body`
  (rozlíši súbory na serveri, ako pri rozšírení). **Pevný strop 1,2/s, vždy jedna požiadavka naraz** (zámok), po 403/429 30 min stop a ×0,75 (min. 0,5/s),
  `doxxbet-state.json`. Viac kariet NEpomáha (DOXXbet ráta požiadavky z adresy; blok 7. 11. pri 5/s, 8. 11. pri ~1,9/s) – nepridávať, nerozkladať na viac adries.
  Jeden rad práce (`next()`): vždy to, čo najviac mešká voči cieľu – zoznamy 15 s, horúce 15 s (prednosť), prvých 15 hľadaných 45 s, ďalších 45 po 4 min,
  ostatné 6 min. Simulácia 40 min (5 horúcich + 200 hľadaných): horúce ~18 s, zoznamy ~16 s, prvých 15 ~63 s, ostatné ~8 min, tempo 1,04/s.
  Naživo 13:54: 240 požiadaviek / 213 s, 0 chýb, bez bloku. `config.json`: `sites` + "doxxbet", `doxx_round_sec` (15), `doxx_hours` (>48 = aj zoznam po zajtrajšku).
  NESMIE bežať súčasne s kartou DOXXbet v rozšírení (používateľ ju 11. 11. zavrel; aj karty Fortuna a Niké). Na Macu `sites: ["nike","tipsport","fortuna","doxxbet"]`.
  V main.mjs spoločná `siteLoop` pre Fortunu a DOXXbet. Test `node tools/bet365-cdp/test-doxx.mjs`.
  Backtest surebetov: server zapisuje históriu len pri odoslaní do Telegramu (stíšený) -> od 13:01 beží záznam v karte panelu (worker, `window.__recDump()`):
  za 30 min 6 surebetov, 3 nad 3 %. Trvalý záznam na serveri zatiaľ nie je (návrh, čaká na pokyn).

- **11. 11. 2026 14:55: DOXXbet – prieskum rýchlejších ciest (používateľ: „skúsme, ale ak to nebude lepšie, nepridávaj“) – NEPRIDANÉ, nerobiť znova.**
  (a) Dávková adresa neexistuje: `GetOfferListByEvents {eventsId:"a,b"}`, `GetOfferList` (aj s filtrom šport/región/liga) aj `GetOfferEventMasterChanceType`
  vracajú LEN hlavný trh (uf:1/uf:186 „Výsledok“: 1, X, 2, 1X, X2, 12). Góly/handicap/oba dajú gól sú len v `GetOfferEventDetail` (151 trhov, ~188 kB, 1 zápas = 1 požiadavka).
  (b) Živý kanál: ASP.NET Core SignalR `https://offer-signalr-web-svk.doxxbet.sk/signalr/`, stránka volá `invoke("ChangeView", nové, staré)`; pohľady `_LIVE`,
  `S_<SportID>` (futbal 54), `S_x_R_y_L_z`, `E_<eventID>` (otvorený detail – web má naraz len jeden). Správy `OddsChanged(oddsID, kurz, stav)`, `EventChanged`.
  Meranie `S_54` 108 s: 271 správ, 96 kurzov, z toho 90 z hlavného trhu (87 live, 3 prematch) -> pohľad športu dáva len 1X2, ktoré už máme zoznamom každých 15 s.
  Vedľajšie trhy by chceli stovky pohľadov `E_` naraz, čo web nerobí (nad rámec bežného správania, riziko bloku) – rovnaký záver ako pri Niké.
  Správna stránka ponuky je `/sk/sportove-tipovanie-online/kurzy?date=TD` (`/sk/sportove-tipovanie-online` vracia 404, požiadavky z nej však fungujú).
  Záloha stavu pred prieskumom: vetva `zaloha/2026-11-11-1445` (= 7ca72d9), Mac `surebet/zaloha-automat-2026-11-11-1445/`. `main` = f211b4f.
  11. 11. 14:20 Telegram znova zapnutý (`SEND_MIN_PROFIT=3`) na pokyn používateľa; po reštarte scannera prvý sken ~96 s (čaká na mŕtve zdroje PulseScore).

- **11. 11. 2026 15:00: `main` = 70e5752 nasadené (používateľ: „všetko nechávam voľnú ruku“ k trom bodom).**
  (1) **DOXXbet 1,5/s** – strop v `doxx.mjs` 1,5 (predvolené 1,2), na Macu `doxx_rps: 1.5`. Po bloku automat sám klesne na 1,125 a 30 min stojí; ak príde blok,
  vrátiť `doxx_rps` na 1,2 a zmazať `doxxbet-state.json` až po 30 min. (2) **Prvý sken po reštarte** už nečaká 90 s na zdroje bez dát: keď bežia vlastné zberače
  (skupiny `ext-…`), na ostatné (PulseScore, Bet365 PS, Chance…) sa čaká najviac `FIRST_SCAN_WAIT_OTHER` 15 s. Zdroje PulseScore ostávajú v nastavení (keby sa vrátil
  platený plán). (3) **Trvalý záznam všetkých nájdených prematch surebetov** `surebet/seen.py` -> `surebets_seen.jsonl` (+ `surebets_seen_open.json` pre žijúce),
  zapisuje scanner po každom skene (surebet sa uzavrie po 20 s bez výskytu; nohy s vekom kurzu z chvíle najvyššieho zisku). Panel `GET /api/seen?hours=24&min=3&dur=0&limit=100`
  (počty, ≥3/5/10 %, dvojice stávkoviek, športy, trhy, po hodinách, riadky). `SEEN_LOG=0` vypne. Test `python -m unittest surebet.test_seen`.
  Dočasný záznam v karte panelu (worker) tým stráca význam. Pozn.: príkaz s `rm -f`/`checkout -B` zamietla ochrana – zlučovať cez `git checkout main` + `git merge`.
  **11. 11. 15:05: PulseScore VYPNUTÝ na pokyn používateľa („vypni, nech sa ich nepýta“)** – `main` = 36db88a, v paneli `PULSESCORE_OFF=1` (nastavenie
  „PulseScore vypnutý“). Zdroje PulseScore (Tipsport, Bet365 Main/Detail, orbitxch, chance…) sa vôbec nevytvoria; `PROVIDERS` ostáva `pulsescore,bet365,bet365detail,extension`,
  lebo `BET365_CHROME_HYBRID` ich pri štarte vyžaduje (odstránenie z PROVIDERS = SystemExit!). Naživo: zdroje len 4× „(rozšírenie)“ + Bet365 z Chrome (1 289 kurzov),
  prvý sken 15 s po reštarte. Hlášky zdravia „Nesťahuje sa: ps3838, stake / žiadne kurzy“ sú len kozmetické. Návrat pri platenom pláne: `PULSESCORE_OFF=0`.

- **11. 11. 2026 ~18:30: vetva `feature/futbal-dalsie-trhy` (z main 24878a8) – ďalšie futbalové trhy z vlastných zberačov, NEnasadené (čaká na „daj do main a nasaď“).**
  Používateľ: „máme aj všetky detaily?“ -> nie; chce ich pridať, ale nič sa nesmie spomaliť: „budeme to porovnávať s terajšou verziou a až potom urobíme záver“.
  Pridané BEZ nových požiadaviek na stávkovky (z detailu, ktorý sa už sťahuje – mení sa len orezanie): `1h_h2h` (výsledok 1. polčasu 1/X/2) z Niké („1. polčas“),
  Fortuny („Výsledok 1. polčasu“), DOXXbetu (uf:60), Tipsportu („Výsledok 1. polčasu“); `dnb` z Fortuny („Výsledok zápasu bez remízy“), DOXXbetu (uf:11), Tipsportu;
  `home_/away_totals_` z Fortuny („<tím> počet gólov“), DOXXbetu (uf:19 domáci / uf:20 hostia, meno v názve musí sedieť), Tipsportu („Počet gólov tímu v zápase“).
  Orezanie treba zmeniť na DVOCH miestach: zberač (`tools/bet365-cdp/{nike,fortuna,doxx,tipsport}.mjs`, na Macu) aj server (`_trim` v extension.py) – jedno bez druhého nič nepridá.
  `extension/inject.js` sa nemenil (rozšírenie tieto stávkovky teraz nezbiera). Dvojtip 1. polčasu, polčasová stávka bez remízy, 2. polčas, rohy, karty: nečítajú sa.
  Výpočet surebetov bez zmeny (1h_h2h = tri stávky, dnb len krížovo s dvojtipom, DNB sám so sebou nie). Testy `python -m unittest surebet.test_more_markets` + testy zberačov.
  Východisko pred zmenou (18:12, main 24878a8): sken 0,7–1,2 s (párovanie 0,5–0,7), 859 zápasov; vek medián/p90: Niké 15/62 s, Fortuna 21/72 s, Tipsport 17/395 s,
  DOXXbet 92/332 s, Bet365 115/233 s; kurzov Niké 7 509, Fortuna 5 246, DOXXbet 3 459, Tipsport 2 372, Bet365 810; `/api/seen` za 3 h: 14 surebetov, 9 nad 3 %.
  Odhad na umelých dátach: +25 % kurzov -> párovanie + hľadanie o ~18 % dlhšie (pri skene ~1 s asi +0,1–0,2 s). Zberače: počet požiadaviek rovnaký, len väčšie odoslané súbory.
- **11. 11. 2026 16:02: falošný tip Brøndby Ž – Rosenborg Ž (4,98 %, potom znova 3,5 % o 16:09)** – automat Bet365 prečítal z detailu 1X2 2,25 / 3,20 / 2,75 (a DNB 1,66 / 2,10),
  na stránke bolo 1,72 / 3,50 / 4,10 (fotka používateľa z tej istej minúty); „✅ overený priamo (pred 0 s)“ znamená len čerstvé čítanie, nie správny kurz. Príčina neznáma
  (čítačka je vec druhého Clauda): 2,75 sedí s hosťami v bloku „Kvalifikuje sa“. Používateľ zmenu (poistku „% nad trhom“) NEchce. História: 19 zo 122 tipov s Bet365 malo neskôr nižší kurz, 7 o ≥ 25 %.
- **11. 11. 2026 18:05: pokrytie.** Tipsport, Fortuna, Niké, DOXXbet berú CELÚ ponuku 4 športov (Tipsport 681/681 futbal, Fortuna 675/675; Niké a DOXXbet zoznamy do konca).
  Bet365 (automat druhého Clauda): hokej 0, volejbal 0, tenis 108 (ostatní 230–339), futbal ~105; zoznamy E… si automat pridáva sám (v `BET365_CHROME_LISTS` nie sú).
  Iné športy (basketbal, hádzaná…) nezbiera nič. Riadky zoznamov Bet365 majú deň v `time_label` („Štv 20:45“), nie v `date_label`.
- **11. 11. 2026 22:10: backtest `feature/futbal-dalsie-trhy` -> zlúčené do main a nasadené na pokyn používateľa (22:05: „tieto dve zmeny nasaď do mainu hneď ako skončí backtest, aj zlúč ich, povoľujem to“).**
  Obsah: futbal `1h_h2h`, `dnb`, `home_/away_totals_` z Fortuny/DOXXbetu/Tipsportu (1. polčas aj Niké) + volejbal `set1_h2h` (víťaz 1. setu; všetky štyri) a nový kľúč
  `pts_totals_X.5` (počet bodov v zápase; Niké „Počet bodov“, Fortuna „Počet bodov v zápase“, DOXXbet uf:238; Tipsport ho vo vzorke nemal). DOXXbet volejbal nemá počet ani handicap setov.
  Tipsport v detaile píše mená skrátene a `nameFull` máva príponu „(odv.)“ -> strany podľa čísla výberu (11/15 bez remízy, 10001/10003/10005 1. polčas a 1. set).
  **Záznam na backtest:** automat cdp-1.5.0, `config.json` `record_sec` (120) + `record_minutes` -> `record/snap-*.json.gz` (posledné odpovede zberačov, stlačené ~2 MB);
  prehratie `python -m surebet.ingest_replay <priečinok>` kódom ľubovoľnej vetvy (orezanie ako server -> čítanie -> párovanie -> find_surebets), Bet365 v zázname nie je.
  **Výsledok (19 snímok 18:26–19:12, tie isté dáta, main b258933 vs. vetva):** surebety ≥ 1 % 0 vs. 0 (medzi štyrmi SK stávkovkami v tom čase nebol žiadny; najbližšie nové trhy -1,3 %),
  kurzov 18 001 -> 21 039 (+17 %), výpočet (čítanie + párovanie + hľadanie) medián 312 -> 361 ms (+49 ms), max 444 -> 551 ms. Kontrola nových trhov medzi stávkovkami: medián odchýlky
  0,6–1,0 % (dnb 440, góly tímu 2 028, 1. polčas 570 porovnaní), 1 rozdiel nad 25 % (Tipsport remíza 1. polčasu 5,43 vs. ~4,1 – skutočný kurz, nie prehodená strana).
  Volejbalová časť v zázname nebola (zberače ju vtedy ešte orezávali) – overiť naživo v `market_families` (set1_h2h, pts_totals).
  Záznam sa po reštarte automatu ~19:00 zastavil už o 19:12 (mal bežať 50 min) – príčina nezistená. `main` sa medzitým posunul (iný Claude: párovanie v2 za prepínačom, upozornenia súkromne) – zlúčené bez konfliktov.
  Na potom (používateľ): DOXXbet dve požiadavky naraz (rizikové, pred spustením sa opýtať); Fortuna `fortuna_hours: 32` na Macu (zápasy nad 32 h server nepoužíva) – čaká na odpoveď.

- **11. 11. 2026 23:10: ZBERAČ TIPOSU (`tools/bet365-cdp/tipos.mjs`, automat cdp-1.6.0, vetva `feature/tipos`) – na Macu beží od 23:02, server časť NEnasadená (čaká na „daj do main a nasaď“).**
  Používateľ: „urob teraz scraper na Tipos“, „urobme to tak lacno“. Neprihlásená karta tipkurz.etipos.sk, každú požiadavku vykoná stránka:
  `POST /WebServices/Api/SportsBettingService.svc/<…>` s JSON telom `{LanguageID: 17, Token, …}` a hlavičkou `Accept: application/json` (bez nej príde XML);
  odpoveď `{Result: 1, ReturnValue: <base64 protobuf>}`, `Result 0` = odmietnuté. `GetWebStandardEvents {CategoryID, From, To, Top: 1000}` = CELÝ šport
  s hlavným trhom v jednej odpovedi (futbal 28, hokej 31, tenis 2, volejbal 41; ~24 kB na šport), `GetWebStandardEventExt {EventID}` = všetky trhy zápasu (~30 kB).
  Kľúč relácie (Token) vydá stránke `GetLiveInitData` pri načítaní; program ho číta z vlastných požiadaviek stránky (CDP `Network.requestWillBeSent`) a používa
  len v tej istej stránke – na server sa neposiela, server ukladá z tela len `CategoryID` / `EventID` (`tipos.safe_body`).
  **MOJA CHYBA, neopakovať:** tvrdil som používateľovi, že kľúč je za reCAPTCHA, a odmietal lacnú cestu. Nebola pravda – `recaptchaSiteKey` je v nastavení
  stránky prázdny, reCAPTCHA je vypnutá. Pred tvrdením, že stránka má ochranu, overiť skutočné nastavenie, nie len cestu v kóde.
  Tempo: vždy jedna požiadavka naraz, predvolene 2/s (strop 3/s, `tipos_rps`), zoznam športu každých `tipos_list_sec` 20 s, okno `tipos_hours` 32;
  detaily: horúce 20 s, prvých 20 hľadaných 45 s, ďalších 60 po 150 s, ostatné 7 min. 403/429 = 30 min stop a tempo ×0,75 (`tipos-state.json`);
  3× `Result 0` = nové načítanie stránky, tri také pokusy za sebou do 15 min = 30 min stop. Nikdy neklikať na kurzy na stránke.
  Server: `surebet/providers/tipos.py` – pri uložení (`save_capture`) sa protobuf rozbalí na malý JSON len s trhmi, ktoré čítame (`WANTED`), stávkovka **Tipos**,
  odkaz `https://tipkurz.etipos.sk/zapas/<id>`, `TIPOS_FEED=1` (návrat 0), `wanted.tipos` / `hot.tipos`. Schéma protobufu je v hlavičke súboru a v `_game/_event/_category`.
  Trhy podľa názvu: futbal „Zápas“, „Dvojtip“, „Stávka bez remízy“, „Celkový počet gólov“, „<tím> celkový počet gólov“, „Obaja dajú gól“, „Handicap“ (Tím 1 (-0.5) / Tím 2 (+0.5),
  len .5), „1. polčas“, „1. polčas - Počet gólov“; hokej „Zápas“/„Celkový počet gólov“/„Handicap“ = RIADNY ČAS (h2h_regtime, rt_), s predĺžením len trhy
  „(vrátane predĺženia a nájazdov)“; tenis/volejbal „Víťaz zápasu“, „1. set - Víťaz“, volejbal „Celkový počet bodov“, „Sety - Handicap“. Tenis píše „Priezvisko, Meno“.
  **Overenie na živých dátach (záznam z Macu 23:07, prehratý kódom vetvy – `ingest_replay` už Tipos pozná):** 286 zápasov do 32 h (futbal 92, tenis 93, hokej 63,
  volejbal 38), spárovaných s inou stávkovkou 267 (93 %); odchýlka ceny od mediánu ostatných – medián 0,6–2,3 % vo všetkých 20 druhoch trhov (40 detailov),
  medián so znamienkom okolo 0 -> žiadne prehodené strany ani zlé trhy. Tipos dáva pri outsideroch (kurz 8–20) o 30–90 % vyššie ceny než ostatní (aj vlastný dvojtip
  a handicap si sedia) – nie je to chyba čítania. Výpočet +~70 ms na sken. Surebet s Tiposom v tom čase žiadny. Nezistené: či Tipos strháva z výhry poplatok.
  Automat: hlásenia aj do `automat.log` v priečinku programu (čítať na diaľku namiesto fotenia okna); `tipos-wanted.json` = ručný zoznam čísel zápasov na detail
  (skúška pred nasadením servera, teraz `[]`). Testy: `python -m unittest surebet.test_tipos`, `node tools/bet365-cdp/test-tipos.mjs`,
  `node tools/bet365-cdp/test-e2e-tipos.mjs` (skutočný Chrome + atrapa stránky, ~50 s). Na Macu `sites` + "tipos"; balík pre Windows Tipos ešte NEobsahuje.
  **11. 11. 23:25 (používateľ: „chceme ho taký dobrý ako je Niké“):** Tipos má rovnaké ciele ako zberač Niké – horúce 6 s, prvých 60 spárovaných 20 s, ostatné 60 s
  (vždy ten, čo najviac mešká voči cieľu), zoznam športu predvolene 10 s (najmenej 5 s), tempo predvolene 5/s, strop 10/s; stále jedna požiadavka naraz, odstup medzi
  začiatkami požiadaviek. Na Macu `tipos_rps: 10`, `tipos_list_sec: 5`. Meranie naživo so skúšobným zoznamom 267 spárovaných zápasov: 5/s = presne 5,0/s (704 / 141 s),
  10/s = reálne 6,9/s (1 394 / 202 s; Niké v tom istom čase 7,8/s), 0 chýb, žiadny blok. Rozbalenie detailu na serveri 0,8 ms (max 2,3 ms pri 227 kB).
  Skúšobný zoznam je po meraní znova `[]` (bez servera by sa detaily sťahovali zbytočne) – detaily pôjdu až podľa plánu servera po nasadení.
  Stav servera 23:23 (main ee1433c): vek medián/p90 Niké 17/39 s, Tipsport 24/39 s, Fortuna 27/70 s, DOXXbet 115/156 s, Bet365 260/519 s; sken 0,6–1,5 s, 748 zápasov.

- **11. 11. 2026 ~23:30: `main` = spojená vetva (ecf1810); NAVRHNUTÉ, V `main` NIE JE: server sa prispôsobuje zberaču (`surebet/env_migrations.py`).**
  Používateľ: „nechcem, aby si bol obmedzený serverovými nastaveniami – spýtaš sa, či môžeš niečo zmeniť, a ja poviem ok alebo nie“.
  Panel pri uložení zapisuje do `.env` VŠETKY nastavenia, preto zmena predvoľby v `config.py` na serveri nič nezmení. Schválená zmena sa
  zapíše do `MIGRATIONS` (len pridávať na koniec) a pri prvom štarte novej verzie sa vykoná raz (značka `ENV_MIGRATIONS` v `.env`).
  Prvá: `OFF_SPORTS` prázdne (hokej zapnutý – zapne aj hokej z PulseScore, ak nie je `PULSESCORE_OFF=1`), `BET365_LIST_MAX_AGE_SEC=600`.
  Táto zmena je len na vetve `claude/gracious-brown-9hnoyv`; do `main` ju nahráva používateľ (alebo po jeho výslovnom pokyne).
- **11. 11. 2026 ~23:50: backtest + HOKEJ V RIADNOM ČASE z Chrome.** Backtest zo `/api/seen` (od 14:54): 37 surebetov, 22 s Bet365
  (futbal 16, tenis 6; 1X2/víťaz 10, O/U 2.5 9, AH 3), použiteľných (≥3 %, ≥60 s, kurzy ≤5 min) 6. `state.pairs` (Tipsport vs Bet365):
  futbal 50 z 211 zápasov, tenis 147 z 386, volejbal 7 z 63, hokej 15 z 91 a ŽIADNY spoločný trh (my s predĺžením, Tipsport riadny čas).
  Preto: stránka „3 možnosti“ hokejovej súťaže `#/AC/B17/C<súťaž>/D48/E170008/F20/` -> zoznam `H<súťaž>`, trh `regtime`, kľúč
  `h2h_regtime` (v stĺpci víťaza tri ceny: domáci, hostia, remíza; góly/hendikep tam sú na celé čiary – nečítajú sa). Zberač ju otvára
  priamo adresou: popisy záložiek aj „Remíza“ posiela Bet365 v rôznych jazykoch (NHL slovensky, česká Extraliga maďarsky).
  NHL áno (16 zápasov), AHL túto stránku nemá. Server: `BET365_CHROME_MAX_AGE_SEC=900` cez `env_migrations.py` (góly O/U 360 -> 860).

- **11. 11. 2026 23:30: Tipos zlúčený do main a nasadený (`main` = 9a48ef7) na pokyn používateľa („daj ho do scriptu s ostatnými“ + odpoveď „Áno, nasaď“).**
  `main` sa medzitým posunul (druhý Claude, 557827a: nezávislý Bet365 zberač, `env_migrations`, uvítací kanál) – zlúčené, konflikt len v `tools/bet365-cdp/main.mjs`
  (obe časti ponechané) a tu. Server bol pred nasadením už na 557827a, takže pribudol len Tipos. Naživo 23:32: zdroj „Tipos (rozšírenie)“ 286 zápasov, 5 978 kurzov,
  vek medián 9 s / p90 32 s (Niké 12 / 59 s), trhy futbal 10 druhov, hokej 6, volejbal 4, tenis len víťaz (detail tenisu server nepýta); sken 0,7–1,7 s, 750 zápasov;
  zberač podľa plánu servera 6,2 detailu/s, 0 chýb. Surebet s Tiposom v tej chvíli žiadny – prvé tipy ešte nevidené.
  Na Macu ostáva `main.mjs` z vetvy `feature/tipos` (bez zmien druhého Clauda v `core.mjs`/`cdp.mjs`) – zlúčený `main.mjs` z main potrebuje aj nový `core.mjs` a `cdp.mjs`,
  nenahrávať ho tam samostatne. Balík pre Windows s Tiposom (`surebet-zberace.zip`, 11 súborov) poslaný 23:27, na Windows neskúšaný; `fetch` v klone nemá refspec –
  pred zlúčením vždy `git fetch origin main` a zlučovať `FETCH_HEAD`. Test `test_bet365_chrome` padá, ak je v priečinku miestny `.env` upravený `env_migrations` (900 s).

- **12. 11. 2026 00:10: CHANCE.SK ako druhý kanál Tipsportu (`tools/bet365-cdp/chance.mjs`, automat cdp-1.7.0, vetva `feature/chance-kanal`, na Macu beží od 00:08; server bez zmeny, v main NIE JE).**
  Používateľ: „ideme spraviť toto?“ / „podme do toho“. Overené naživo: chance.sk má rovnaké API (`/rest/offer/...`), rovnaké čísla zápasov aj kurzy ako tipsport.sk
  (zoznam futbalu 701/701 zápasov s piatimi rovnakými kurzami, detail 112/112 kurzov vrátane čísel výberov). `ChanceCollector`: len DETAILY spárovaných zápasov
  s nepárnym číslom od 16. miesta v `wanted.tipsport` (`chance_from` 15), každý najviac raz za `chance_goal_sec` 120 s, tempo `chance_rps` 1/3 (strop 1/s), jedna požiadavka naraz;
  odosiela pod adresou Tipsportu (`https://www.tipsport.sk/rest/offer/v3/matches/<id>`), odpoveď o inom zápase zahodí. Tipsport tieto zápasy vynechá (`d.partner().takes(id, i)`),
  zoznamy, overenia tipov a horúce zápasy ostávajú na ňom. **Blok (403/429) na Chance = kanál 30 min stojí, tempo ×0,75 (`chance-state.json`), Tipsport si zápasy berie späť;
  blok Tipsportu = stojí aj Chance – blok jednej stránky sa NEobchádza druhou.** Stav Chance sa na server neposiela (len `automat.log`).
  `config.json`: `sites` + "chance" (len spolu s "tipsport"). Test `node tools/bet365-cdp/test-chance.mjs`. Na Mac išli s tým aj `core.mjs` a `cdp.mjs` z main
  (Mac = main + chance; záloha `surebet/zaloha-automat-2026-11-12-0010/`). Prvých 5 min: Chance 81 detailov, 0 chýb, žiadny blok; server TipsportCZ kurzov 1 963 -> 2 750,
  vek p90 286 -> 116 s (medián 19 -> 32 s; krátke meranie po reštarte – overiť dlhším behom). Zvýšenie tempa (`chance_rps` až 1) len po dlhšom behu bez bloku a so súhlasom používateľa.
