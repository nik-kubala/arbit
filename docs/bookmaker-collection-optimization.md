# Optimalizácia zberu stávkoviek (27. 11. 2026)

Báza: `1690686` (`feat/remote-server-optimization`), vetva `feat/bookmaker-collection-optimization`.
Pôvodná optimalizácia aj jej integrácia prebehli bez nových požiadaviek na stávkovky a bez zvýšenia
tempa (`FORTUNA_MIN_INTERVAL`, `*_rps`). Prevádzkový postup je v [návode na nasadenie](remote-server-deployment.md#ručná-prevádzka-na-proxmox2).
Rozlišujeme: **živé** = merania 25./27. 11. na serveri, **záznam** = HAR/fixtures, **simulácia** =
`surebet/fortuna/schedsim.py` nad skutočným `PrematchEngine` vo virtuálnom čase, **hypotéza** = neoverené.

## Fortuna PRE-MATCH

### Čo ukázal živý test 27. 11. (release 2019b54, 3 547,7 s)
- 13 827 požiadaviek (3,90/s pri strope 4/s): 11 115 detailov, katalóg 2 711 (0,764/s, 19,6 %).
  Latencia p50/p95 63/118 ms – úzke hrdlo je rozpočet požiadaviek, nie vlákna.
- Prvé úplné pokrytie detailov ≈ 893 s (história Inspectora: 2 700 zápasov s trhmi v t+893 s);
  `first_complete_sec` 1 719 je artefakt definície úplnosti (vyžaduje aj čerstvé zoznamy turnajov).
- Pevné pásma 120/300/900/3 600 s: dopyt 4,77/s > 4/s, vzdialené zápasy (> 24 h) dostali novú snímku až
  po hodine → „žiadny druhý úplný prechod“ v 59 min a p95 veku ~2 900 s je **dizajn pásiem**, nie porucha.
- Len ~10 % obnov detailu prinieslo akúkoľvek zmenu (854 z ~8 270; 398 zápasov so zmenou).

### Alternatívne zdroje (záznamy, bez nových požiadaviek)
| Zdroj | Stav dôkazu |
|---|---|
| WS STOMP `/topic/offer/sk/fixtures` | **potvrdené**: len LIVE zápasy (2 501 UPDATE, 0 PREMATCH za 25 min), bez kurzov a verzie |
| WS `market.{fid}` pre PREMATCH | **potvrdené nie**: 0 MARKET rámcov za 26 min |
| `/fixtures/markets/overview` | **potvrdené**: len 3 hlavné trhy na zápas; dávka overená len pre 2 ID |
| ETag / Last-Modified / podmienené GET | **potvrdené nie** (detail/prehľad bez validátorov, `cf-cache-status: BYPASS`) |
| športový zoznam `sport/{sid}/matches?pageSize=200` | **hypotéza** (používa ho `tools/bet365-cdp/fortuna.mjs`, telo nezaznamenané) – mohol by zrezať katalóg 0,76 → ~0,1 req/s |
| `structure/fixtures?fixtureIds=a,b` | **hypotéza** |
| brotli | **záznam**: detail 1,86 MB → 67 KB br; gzip nezmeraný; serverový venv brotli nemá |
| LIVE `sport/{sid}/overview-markets` | **záznam**: nesie celé trhy LIVE zápasov športu, natívny klient ho len počíta |

Úplný PRE-MATCH zdroj okrem detailu na zápas nie je doložený → Fortuna ostáva „1 detail = 1 požiadavka“.

### Zmeny
- `fit` (predvolene zapnuté): pásma detailu sa násobia spoločným faktorom tak, aby detail + štruktúra
  vyšli na nominálnu kapacitu pruhu; 0,5×–4× pásiem, z `FORTUNA_MIN_INTERVAL` a latencie úspešných čítaní,
  nie z adaptívneho spomalenia ani timeoutov (inak by výpadok predĺžil `max_age` a staré kurzy by ostali
  použiteľné – zachytené simuláciou 503 a testom s tromi timeoutmi).
  Integrácia započítava aj horný strop intervalu: pri pásmach 60/200 s, strope 300 s a zvyšnom
  rozpočte 0,01/s je potrebná mierka 2,5, nie 2,167. Je to výpočet dopytu; HTTP pruh má stále vlastný limit.
- Nový tvar pásiem 180/400/900/1 800 s (najlepší alebo rovnaký vážený podiel zastaraných kurzov v oboch
  rozloženiach).
- Jedna chyba detailu (404 / nie zoznam) už natrvalo nezúži zápas na 3 trhy prehľadu – detail sa znovu
  skúsi po `detail_reprobe_sec` (30 min) jedným pokusom; zlyhaný pokus vráti zápas na prehľad ako hlavný
  kanál (s jeho pásmom), nie na opakovanie detailu každú minútu.
- Platnosť (`max_age`) sa počíta z rozvrhu v čase potvrdenia, uloženého v tej istej snímke ako trhy:
  detail z mierky `fit` (`FixtureView.detail_scale`), prehľad z jeho úlohy v čase odoslania požiadavky
  (hlavný kanál / bočný popri detaile, `FixtureView.overview_side`; odpoveď tesne po konci 404 pauzy rolu
  nezmení). Neskoršia zmena mierky (boost, katalóg) ani zlyhaný pokus o detail ju nepredĺžia ani nezmenia
  exportný token. Zápas bez potvrdeného detailu má pevné pásmo (mierka 1).
- Ohraničená diagnostika v `status()`: `refresh_gap_sec` podľa pásma, `queue_delay_sec`,
  `first_detail_wait_sec` (posledných 4 096), `schedule.fit_scale`.
- `boost()` má strop 25 % kapacity (4 req/s → 30 zápasov). Scanner na serveri (`RemoteAdapter`) boost
  doteraz neposielal vôbec. `POST /odds/v1/boost` akceptuje len nakonfigurovaný `X-Odds-Token`
  (≤200 ID, 64 KiB, čítanie ≤5 s). Funguje cez `python -m surebet.ingestion serve` aj
  `INGEST_SERVE=1 python -m surebet.main`, len pre lokálny adaptér – prijatý boost sa nepreposiela.
  Odosielateľ drží jedno pracovné vlákno a jednu čakajúcu dávku na producenta. Pomalý producent nezdrží
  ostatných; `stop()` zahodí čakajúcu dávku, rozpracované volanie drží slot až do konca aj pri
  okamžitom `start()`. Brána a receivery boost nepodporujú; čítanie `surebet-odds/1` sa nemení.

### Simulácia pri 4 req/s (3 h, ustálená posledná hodina)
Kalibrácia „starého“ kódu proti živému testu: 3,95 vs 3,90 req/s, prvé pokrytie 870 vs 893 s, užitočná
obnova 0,11 vs ~0,10. Zmeny kurzov sú Poissonov **predpoklad** (benchmock), nie meranie; vážený podiel
zastaraných = váhovaný rýchlosťou zmien. Nástroj `surebet/fortuna/schedsim.py`, posledný beh vrátane
opráv z tretej recenzie; pokrytie a prechody sa merajú voči celej ponuke simulovaného sveta (aj zápasom,
ktoré plánovač ešte neobjavil), počty požiadaviek zahŕňajú aj odpovede 503.
Ide o pôvodné výsledky pred integračnou opravou výpočtu pri hornom strope. Nie sú meraním nasadenej verzie.

| Beh | req/s | vek p50/p95/max s | zastarané % (vážené) | medián obnovy <1 h / 1–6 h / 6–24 h / >24 h s |
|---|---|---|---|---|
| starý kód, večer 27. 11. | 3,95 | 623 / 3 067 / 3 764 | 8,5 (10,1) | 118 / 290 / 888 / 3 364 |
| nový, večer | 3,88 | 497 / 1 530 / 1 779 | 6,1 (9,4) | 168 / 375 / 835 / 1 649 |
| pásma 240/450/900/1 500, večer | 3,94 | 455 / 1 234 / 1 430 | 5,5 (9,6) | 214 / 375 / 800 / 1 335 |
| starý, rozloženie 19. 11. (ďaleké) | 3,36 | 1 398 / 2 878 / 3 664 | 9,7 (11,7) | 113 / 275 / 791 / 3 048 |
| nový, rozloženie 19. 11. | 3,86 | 510 / 1 363 / 1 490 | 5,3 (8,1) | 142 / 309 / 700 / 1 407 |
| starý, polovičná ponuka | 2,51 | 584 / 2 768 / 3 579 | 7,4 (9,6) | 109 / 271 / 631 / 3 144 |
| nový, polovičná ponuka | 3,95 | 282 / 802 / 928 | 2,9 (5,0) | 87 / 196 / 426 / 861 |
| `max` (rovnomerne), večer | 4,00 | 417 / 795 / 837 | 5,7 (14,9) | 442 / 533 / 677 / 734 |
| starý, výpadok 10 min (503) | 3,29 | 850 / 2 938 / 3 925 | 9,7 (12,8) | 173 / 399 / 1 164 / 3 611 |
| nový, výpadok 10 min (503) | 3,23 | 728 / 1 834 / 2 248 | 8,1 (12,6) | 218 / 485 / 1 068 / 2 031 |

Prvé úplné pokrytie detailov (celá ponuka pri štarte) 870 s (polovičná ponuka 480 s) vo všetkých behoch.
Úplný prechod celej ponuky existujúcej na jeho začiatku: starý kód 4 100–4 700 s, nový 1 900–2 100 s,
pásma 240/450/900/1 500 1 500–1 950 s, `max` 780–1 110 s. Nepoužiteľné (vek >
`max_age`) 0 v ustálenom stave bez výpadku. Výpadok: starý aj nový kód rovnako fail-closed (priemerne
~150 kurzov mimo `max_age` v hodnotenom okne) – `fit` beží z nominálnej kapacity, takže spätné pauzy
platnosť nepredĺžia. Pásma 240/450/900/1 500 sú lepšie nevážene, predvolené 180/400/900/1 800 vážene
(skoré zápasy menia kurzy častejšie) → ostávajú predvolené.

**Dosiahnuteľné pri 4 req/s:** rovnomerný prechod ≈ 2 717 / (4 − 0,6…0,76) ≈ 800–840 s (vek p95 ~800 s,
ale aj zápas o 30 min len raz za ~450 s). Tipos-like 180 s pre celú ponuku by potreboval ~16 req/s → bez
hromadného zdroja nedosiahnuteľné.

### Overenie, ktoré vyžaduje súhlas (nové požiadavky)
A dávka prehľadu 20/60 ID (~36 GET pri 1 req/s) · B prehľad vs detail pre > 6 h (8 GET) · C až potom
bočný kanál s dávkou 5–10 · D športový zoznam `matches` (4 GET: ID, `pagingInfo`) · E `fixtures?fixtureIds`
(2 GET) · F podmienené GET (6 GET) · G LIVE `overview-markets` (1 WS 60 s) · H brotli (2 GET) · I kapacita
WS odberov (`python -m surebet.fortuna.probe r10 … --max-subs 500`).

## Tipos (referencia)
Prečo rýchly: jeden zoznam športu = úplný detail (`GetWebStandardEvents` s 342 GameIds, ~48 požiadaviek
na prechod namiesto ~2 400), jeden pruh 1 req/s, cyklus štart-štart 180 s, odstránenie len po úplnom
prechode. Opravené: chyba jedného športu prerušila celý prechod; chýbajúci `UnpaginatedEventCount`
mohol zmazať zápasy; `Result 0` držal neplatný token. Čiastočné zlyhanie nechá Tipos použiteľný.
Opakovaná plná stránka bez deklarovaného počtu ukončí len dotknutý šport ako neúplný. Stav
posledného dokončeného prechodu platí aj pri už rozbehnutom ďalšom prechode. Úspešné úplné čítanie
športu nahradí chybnú sondu z toho istého prechodu.

## Ostatné zberače
| Zberač | Mechanizmus | Zistenie | Zmena |
|---|---|---|---|
| DOXXbet | CDP, zoznamy dňa 15 s + detail | novší zoznam prepisoval detailné trhy (25. 11.: 96 % `market_new` boli znovuvytvorené) | zlúčenie trhov, `/double` preberá suspendovanie, poradie detail/zoznam; strop horúcich podľa tempa (sim čerstvé ≤600 s 57 → 72 % pri 1/s) |
| Niké | CDP, detail na zápas, 1 req/s | strop ~109 zápasov čerstvých pri `max_age` 120 s; 32–168 h sa nezbiera | plán bez začatých zápasov, novší začiatok zo zoznamu |
| Stake | CDP GraphQL, 1 req/s | len 44 % zápasov malo kurzy, ľahké zoznamy vyhladovali rotáciu | plný prechod obnoví katalóg, striedanie rotácie, plán číta plné prechody, `disc_capped` |
| Synottip | CDP, celý zoznam športu (Tipos-like) | zmiešaná dávka bez počtu mohla mazať | uzatvára len stránka s deklarovaným počtom |
| Tipsport | CDP fetch, 1/s, objemový limit (~880 req → 429) | zlyhaný detail sa opakoval každých 5 s | exponenciálna pauza 10 → 900 s, kódy HTTP v stave |
| Bet365 | receiver + hub (rozšírenie) | 0 PREMATCH 25. 11. (stránka nedoručila dáta) | počítadlo zahodených správ |

Integračná kontrola DOXXbetu: starší detail nevráti čas začiatku ani stav zápasu pred novšie
pozorovanie; prehľad bez výberov dvojtipu ho nesmie znovu otvoriť. Stake plánuje podľa novšieho
začiatku z ľahkého zoznamu bez obnovy platnosti jeho cien; vypnuté športy neberú slot plnému čítaniu.

Tipos-like čerstvosť je reálna pre zdroje s hromadným úplným zoznamom (Tipos, Synottip, čiastočne DOXXbet
pre hlavné trhy). Fortuna, Niké, Tipsport a Stake sú pri dnešných tempách viazané „1 požiadavka na
zápas/turnaj“.

## Odporúčané živé overenie
1. Bez zmeny kódu nechať bežať reláciu 2019b54 (≥ 2 h) a uložiť `ingest_status.json` + históriu Fortuny.
2. Nasadiť vetvu ako novú release, rovnaké tempo, len Fortuna + Tipos 3 h; porovnať `refresh_gap_sec`,
   vek p50/p95, `fit_scale`, počty požiadaviek.
3. Potom brána (DOXXbet, Niké, Stake) a scanner; Tipsport/Synottip/Chance len po ručnom `resume`.
