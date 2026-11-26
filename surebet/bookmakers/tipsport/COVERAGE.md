# Tipsport SK – pokrytie

Posledné meranie: 26. 11. 2026 · zdroj čísel: záznamy vo `surebet/tipsport_feed/fixtures` (5. 11. 2026), `python -m surebet.ingestion evidence tipsport`

## Zhrnutie

Mapovanie je dokázané na záznamoch: všetkých 113 zápasov LE snímky, 111 po prehratí 65 udalostí, 286 trhov a 622 výberov prejde do kontraktu bez straty a 118 trhov dostane doložený význam (17 typov). Do arbitráže sa z LIVE záznamu dostane 35 zápasov / 104 trhov / 215 kurzov, v druhej nezávislej LIVE relácii 67 / 209 / 429 (to je aj 228 trhov s významom v 20 typoch). Predzápasové snímky (detail, TOP, päť ponúk) sa mapujú tiež bez straty, ale natívna predzápasová vetva je zámerne nepoužiteľná, takže z nej do arbitráže nevstúpi nič. Druhý producent `prematch-cdp` (CDP brána) tie isté predzápasové dáta doručuje ako použiteľný zdroj: detail `8424987` dá 14 trhov / 40 výberov, z toho 4 trhy / 12 kurzov do arbitráže. Proti skutočnej stránke nebolo nič z tohto overené a LIVE snímka LMEG obsahuje len 2–6 z desiatok trhov, ktoré stávkovka pri zápase uvádza – to je nameraná medzera, nie úplnosť.

## Overené športy, súťaže, zápasy a trhy

Tabuľka je výstup `python -m surebet.ingestion evidence tipsport` bez úprav (jeden riadok = jeden súbor záznamu):

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
| live/entities_snapshot + odds_snapshot + updates_tezt.jsonl | 68 (68) | 9 | 35 | 207 | 36 | 451 (409) | 118 (17) | 35 / 104 / 215 |
| live/live_capture_2026-11-05.jsonl | 100 (100) | 9 | 53 | 328 | 39 | 691 (618) | 228 (20) | 67 / 209 / 429 |
| prematch/match_detail_8424987.json | 1 (0) | 1 | 1 | 14 | 9 | 40 (40) | 4 (2) | 1 / 4 / 12 |
| prematch/top_matches_context.json | 29 (0) | 3 | 7 | 56 | 3 | 139 (139) | 0 (0) | 0 / 0 / 0 |
| prematch/offers/competition_6021.json | 8 (0) | 1 | 1 | 16 | 1 | 40 (39) | 8 (1) | 8 / 8 / 24 |
| prematch/offers/competition_9703.json | 5 (0) | 1 | 1 | 10 | 1 | 25 (24) | 5 (1) | 5 / 5 / 15 |
| prematch/offers/esporty_188.json | 54 (0) | 1 | 18 | 52 | 1 | 104 (102) | 50 (1) | 49 / 49 / 98 |
| prematch/offers/florbal_14.json | 8 (0) | 1 | 2 | 16 | 1 | 40 (39) | 0 (0) | 0 / 0 / 0 |
| prematch/offers/supersport_20.json | 21 (0) | 1 | 3 | 42 | 1 | 105 (92) | 21 (1) | 17 / 17 / 51 |

Detail záznamov, ktorý tabuľka nezobrazuje (rovnaký príkaz):
- LIVE `entities+odds+updates`: 9 natívnych športov, z toho `16`→soccer, `188`→esports, `23`→icehockey, `40`→tabletennis, `43`→tennis, `7`→basketball a `18`/`37`/`88` nezmapované (golf, snooker, bedminton). Kľúče v arbitráži: `h2h` 30, `games_totals` 20, `set1_h2h` 11, `set2_h2h` 10, `set1_games_totals` 8, `set2_games_totals` 8, `set2_pts_totals` 3, `1h_h2h` 2, `h2h_regtime` 2, `set1_pts_totals` 2, `set4_pts_totals` 2, `pts_ah` 1, `pts_totals` 1, `q2_h2h` 1, `q2_pts_totals` 1, `set3_h2h` 1, `set3_pts_totals` 1. Vyradené zápasy: `no_engine_markets` 24, `sport_unmapped` 5, `fixture_closed` 4. Vyradené trhy: `unclassified` 76, `market_suspended` 14. Najčastejšie neklasifikované typy: `WINNER_GAME` 22×, `ASIAN_TOTAL_WHOLE_MATCH_GOALS` 15×, `XTH_GOAL` 13×, `WINNER_3W_2W_2W_3U` 12× (ešporty majú len 1/2), `ASIAN_TOTAL_QUARTER_POINTS` 5× a `ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS` 5× (ešporty bez jednotky).
- Druhá LIVE relácia `live_capture_2026-11-05.jsonl`: 100 zápasov, 328 trhov, 691 výberov, 228 trhov so sémantikou (20 typov), do arbitráže 67/209/429. Nezávislá od prvej snímky (iný čas, iné zápasy) – potvrdzuje, že mapovanie nie je našité na jednu snímku: volleyball má len táto relácia (2 trhy `WINNER_3W_2W_2W_2U` s labelmi 1/2 → `h2h`) a jediný trh `ASIAN_TOTAL_HALFTIME_POINTS` (label „1.pol“ → `1h_pts_totals`). `market_suspended` 18 zahŕňa aj basketbalový 2. polčas, ktorý je v zázname pozastavený (hosť bez kurzu).
- Detail `8424987` (hádzaná): 9 tabuliek → 14 trhov / 40 buniek; klasifikované 4 trhy (typ `WINNER_3W`: 1X2 a dvojitá šanca zápasu aj 1. polčasu), do arbitráže 4 trhy / 12 kurzov (`h2h_regtime`, `dc`, `1h_h2h`, `1h_dc`; dvojtip riadneho času engine berie vo všetkých športoch s remízou, samostatne iba v pokrytí osi rozdielu skóre). Tabuľka „Výsledok 1. polčasu“ nemá kódy výsledkov (bunky 10001/10003/10005), roly sa preto čítajú z mien, ktoré v tom istom zápase doložil trh s kódmi 1/0/2 a 10/12/02; bez nich trh zostáva bez významu.
- Ponuky: hádzaná `competition_6021` 8 zápasov → 8 trhov v arbitráži, `competition_9703` 5 → 5, `supersport_20` 21 → 17, ešporty `esporty_188` 54 zápasov → 49, florbal `florbal_14` 8 zápasov → 0 (`sport_unmapped`). TOP 29 zápasov → 0 (nemá identitu typu trhu).
- CDP zdroj `prematch-cdp` (testy `tests_cdp.py`, rovnaké fixtures, iná cesta): detail `8424987` → 1 zápas / 14 trhov / 40 výberov, `complete=True`, `max_age` 300 s; zoznam `supersport_20` → 21 zápasov / 42 trhov / 105 buniek, `complete=False` (prehľad). Mapovanie dá tie isté `matchId`/`eventId`/`oppId` aj kurzy ako natívna vetva (test `test_cdp_matches_native_hub_ids_and_prices`), takže čísla v tabuľke platia aj pre CDP. Namerané cez `bridge.export` pri čase záznamu: samotný detail = 1 zápas / 4 trhy / 12 kurzov (`h2h_regtime`, `dc`, `1h_h2h`, `1h_dc`), samotný zoznam = 17 zápasov / 17 trhov / 51 kurzov (4 zápasy `no_engine_markets`, 21 trhov `unclassified`, 4 `market_suspended`), oboje spolu = 17 zápasov / 20 trhov / 60 kurzov – detail prepíše ceny toho istého zápasu zo zoznamu (2 trhy namiesto 1); po `max_age` detailu slovo berie novší zoznam, aby zápas neuviazol v `stale` (test `test_cdp_stale_detail_yields_to_newer_list_but_stays_wanted`).

## Dôkazy úplnosti

- **Zápasy LIVE:** deklarovaný zoznam je LE snímka servera. Prvá snímka má 113 zápasov, po prehratí 65 zaznamenaných udalostí 111 (dva zápasy odišli z LIVE zoznamu) a z toho 68 exportovateľných (`notStarted=false`, z toho 4 ukončené). Mapovanie drží všetkých 68; test `test_recorded_is_valid_and_keeps_everything` porovnáva počty s prehratým stavom a surovou snímkou.
- **Trhy a výbery LIVE:** 286 trhov / 622 výberov v konečnom stave. Nezávislá aritmetika nad surovou snímkou (622 = 628 buniek v snímke + 109 pridaných − 115 odobratých udalostí) je v tom istom teste. Snímka nemá osirelé kurzy (`orphan_markets = 0`), takže sa nič nestratilo tichým pádom na neexistujúci zápas.
- **Trhy PREMATCH:** každý riadok tabuľky je porovnaný s počtom buniek v surovom JSON (detail 14/40, ponuky 16/40, 10/25, 52/104, 16/40, 42/105, TOP 56/139). Test počíta bunky nezávisle od parsera.
- **Deklarované vs. zozbierané (runtime):** `Coverage.declared` LIVE = 111 zápasov a súčet `countEventTables` 818 (konečný stav záznamu), `pending` = 43 zápasov pred začiatkom. PREMATCH `declared` = 25 `SUPERSPORT` a 301 `COMPETITION` z katalógu. `complete=True` len pri LIVE objavovaní; pri PREMATCH `None` (nedá sa potvrdiť).
- **Medzera, ktorú netreba skrývať:** `countEventTables` (44 pri futbalovom zápase) vs. 2–6 trhov v LMEG snímke. `coverage.measure` to hlási ako „menej trhov, než stávkovka uvádza“ a 66 zápasov ako čiastočný zoznam trhov; to je presne dôvod, prečo LIVE export nie je úplná ponuka Tipsportu.
- **Nezávislý zdroj:** neexistuje. Nikto neporovnal tieto počty s živou stránkou ani s druhým projektorom; všetko sú záznamy z 5. 11. 2026.

## Dostupné verzus zbierané

| Čo stávkovka ponúka | Zbierané | Prečo nie viac |
|---|---|---|
| LIVE zápasy z LE snímky | áno, všetky (okrem pred začiatkom a ukončených ako LIVE cien) | `notStarted` nie sú LIVE ceny; ukončené sa posielajú ako `closed` a most ich vyradí |
| LIVE trhy zobrazené na stránke | áno, všetky z LMEG snímky | detailové kanály (`LMJPID`, MID/UO) rozšírenie v bežnom režime neodoberá |
| Ostatné LIVE event tables (server ich deklaruje) | **nie** | vyžadujú per-zápasový detail/socket; meraná medzera, nie tichý výpadok |
| Prémiové trhy (totaly, handicapy, sety, gamy, polčasy, hráčske) | čiastočne: sety/gamy/štvrtiny, body polčasu aj vč. predĺženia a 1. polčas detailu majú význam; ostatné bez | chýba dôkaz o rozsahu (riadny čas vs. predĺženie) alebo o jednotke; `KNOWN_UNMAPPED`/`note` pri každom type |
| 18 nemapovaných športov | áno, `sport_unmapped` | scanner ich nemá (florbal, futsal, box, golf, snooker…) |
| PREMATCH katalóg, ponuky, TOP, detail (natívna vetva) | áno, snímky | zdroj je nepoužiteľný, do arbitráže nevstupuje |
| PREMATCH detail a ponuka (CDP zdroj `prematch-cdp`) | áno, celé trhy detailu aj ceny ponuky | detail je úplný (`complete=True`, `prices` pre všetky trhy); ponuka je prehľad (`complete=False`, len jeden trh na zápas), takže jej ceny vstupujú do arbitráže, ale nesmú sa považovať za úplnú ponuku |
| Bulk pohľady (CDP zdroj `prematch-cdp`, `v3/offer`) | áno, jeden pohľad = jeden trh všetkých zápasov (predvolene 43 názvov, obnova 120 s) | trh nesie identitu pohľadu a buniek, nie doložený význam (`semantics=None` + `note`); ceny zvyšujú pokrytie, ale `complete` nikdy nenasadzujú a novší detail ich pre zápas prekrýva |
| Stávkové karty, tikety, prihlásenie | **nie** | mimo verejných dát a mimo pravidiel repozitára |
| Historické kurzy | **nie** | adaptér drží len posledný stav |

## PREMATCH a LIVE

- **LIVE:** zbiera sa z LE/LMEG snímok a verziovaných LE/LMEG udalostí cez receiver; záznam je dôkaz pre mapovanie aj pre kontinuitu (medzera verzie → STALE, test `test_update_stream_replay`). Živý beh nebol meraný.
- **PREMATCH:** zbiera sa z REST snímok (`v6/sports`, `v1/matches/top`, `v2/offer`, `v3/matches/<id>`); záznamy dokazujú tvary a počty, nie kontinuitu. Zdroj je preto vždy `usable=false` a do arbitráže nevstúpi ani jeden predzápasový kurz.
- **PREMATCH cez CDP (`prematch-cdp`):** tie isté endpointy (`v2/offer`, `v3/matches/{id}`) čítané Chrome kartou zberača. Každý detail je úplná snímka trhov zápasu, preto je zdroj použiteľný, `complete=True`, `max_age` 300 s a do arbitráže vstupujú jeho klasifikované trhy. Zoznam ponuky je prehľad (`complete=False`, `declared_markets` z `countEventTables`), takže sám o sebe ceny do arbitráže neprinesie. Bulk pohľady (`v3/offer`, jeden `matchView` pre všetky zápasy a športy, predvolene 43 názvov, obnova `tipsport_bulk_sec` = 120 s) nesú ceny mnohých zápasov naraz, ale trh je identifikovaný pohľadom (`semantics=None`, `note` meno pohľadu), preto zvyšujú pokrytie cien, nie počet porovnateľných trhov; `complete` nikdy nenasadia a novší detail je pre celý zápas autoritatívny. Živý beh nebol meraný a reálna odpoveď `v3/offer` v repozitári nie je – testy používajú syntetické telo.

## Čerstvosť a obnova

- `max_age` LIVE = 30 s (rovnaké ako `LIVE_MAX_AGE_SEC` v `config.py`), PREMATCH = 300 s. LIVE `confirmed_at` = čas posledného rámca, PREMATCH `confirmed_at` = čas svojej snímky (po trhoch).
- Zdroj je nepoužiteľný pri DISCONNECTED (15 s bez kontaktu), STALE (medzera verzií, chybný patch, 45 s ticho) a pri PREMATCH vždy. Testy: `test_unusable_states` (žiadne dáta, medzera, predzápas), `test_update_stream_replay` (duplicita, medzera, obnova novou snímkou), `test_snapshot_delta_removal_resync` (delta, potvrdenie, `removed`, resync).
- Namerané intervaly obnovy: **žiadne**. Záznamy sú dve snímky a 65 udalostí; rýchlosť LIVE aktualizácií sa z nich nedá určiť a adaptér ju ani nemeria.
- Po strate kontinuity sa ďalšia dávka pošle ako snímka (`BatchBuilder.reset` cez `resync`); test to overuje pre LIVE aj PREMATCH.

## Sémantika trhov

- **Klasifikované (6 rodín pravidiel):**
  1. Víťaz zápasu: `WINNER_3W_2W_2W_3U`/`WINNER_3W`/`WINNER_WHOLE_MATCH` s výsledkami 1/0/2 → winner/3/match/regulation (`h2h` pri futbale, `h2h_regtime` pri hokeji, basketbale a hádzanej); `WINNER_3W_2W_2W_2U` a dvojcestná ponuka → winner/2/match/na (`h2h` pri tenise, stolnom tenise, volejbale a ešportoch – volejbal doložil záznam `live_capture_2026-11-05.jsonl` trhom „Zápas“ s labelmi 1/2 bez segmentu).
  2. Dvojitá šanca: sady 10/12/02 → double_chance/3/match/regulation (`dc` pri futbale a hokeji).
  3. Víťaz segmentu: `WINNER_2W_SET` (tennis, tabletennis, volleyball) → winner/2/setN/na (`setN_h2h`); `WINNER_QUARTER` (basketbal, 3-cestný s remízou) → winner/3/quarterN/regulation (`qN_h2h`); `WINNER_HALFTIME` → winner/3/halfN/regulation (`1h_h2h`/`2h_h2h`). Obdobie je z natívneho `label` („2.s“/„2.št“/„1.pol“/„2.pol“), nie z čísla skupiny ani z kódu trhu.
  4. Čiarové trhy: `ASIAN_TOTAL_WHOLE_MATCH_GAMS`/`ASIAN_TOTAL_SET_GAMS` (tenis, gamy), `ASIAN_TOTAL_SET_POINTS` (stolný tenis, volejbal, body), `ASIAN_TOTAL_QUARTER_POINTS` (basketbal, body štvrtiny), `ASIAN_TOTAL_HALFTIME_POINTS` (basketbal, body polčasu), `ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS` (basketbal, body vrátane predĺženia) a `ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME` (basketbal, handicap vrátane predĺženia). Bunky nesú rolu a čiaru (`- N`/`+ N`, `1 (+ N)`/`2 (- N)`); obe strany musia dať zrkadlovú čiaru.
  5. Tabuľky bez kódov výsledkov (prematch detail): `WINNER_3W-1/2` s názvom „Výsledok 1. polčasu“ má v bunkách poradové čísla ponuky (10001…), preto sa roly čítajú z mien výberov, ktoré v tom istom zápase doložil trh s kódmi (`Viborg Ž` = 1 = home, `Remíza` = 0 = draw, `Esbjerg Ž` = 2 = away; `Neprehra…`/`Nebude remíza` = 10/12/02). Dáva winner/3/half1/regulation a double_chance/3/half1/regulation (`1h_h2h`, `1h_dc`). Neznáme meno, neúplná sada rolí alebo šport bez polčasu = bez významu.
- **Dôkaz:** sada výsledkov v dátach (1/0/2, 1/2 alebo 10/12/02), kód typu trhu, natívny `label` segmentu a tvar buniek (`- N`/`+ N`, `1 (+ N)`/`2 (- N)`, zrkadlo). Predĺženie sa berie len z typu/názvu („…WITH_OVERTIME…“, „vrátane predĺženia“). Futbalový 1X2 a dvojitú šancu prevzal legacy provider (`providers/tipsport_sk_live.py:1-10`) – voči pravidlám Tipsportu **NEOVERENÉ**.
- **Opravená chyba (26. 11. 2026):** `WINNER_HALFTIME` sa predtým klasifikoval vždy ako 1. polčas, hoci ten istý kód nesie oba polčasy; v zázname `live_capture_2026-11-05.jsonl` má basketbalový trh `label` „2.pol“ (Cairns – Illawarra). Teraz je obdobie z `label` a bez neho sa trh neklasifikuje; test `test_half_period_is_not_interchangeable` dokazuje, že 2. polčas nevytvorí arbitráž s 1. polčasom.
- **Neklasifikované (8 typov / 76 trhov v prvom LIVE zázname, 10 / 93 v druhej relácii, 7 / 10 v detaile):** najčastejšie `WINNER_GAME` (22× a 50×, vyhodnotenie gamu nie je doložené), `ASIAN_TOTAL_WHOLE_MATCH_GOALS` (15× a 11× – futbal zakázaný `AGENTS.md`, hokej bez doloženého rozsahu, ešporty bez jednotky), `XTH_GOAL` (13× a 9×), `WINNER_3W_2W_2W_3U` s výsledkami 1/2 (12×, ešporty), `ASIAN_TOTAL_QUARTER_POINTS` a `ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS` pre ešporty (po 5×). V detaile `ASIAN_TOTAL-1/1`/`TOTAL_PARTICIPANT-1/1`/`ASIAN_HANDICAP_2W_AWAY-1/1` (hádzaná, rozsah riadny čas vs. predĺženie nie je doložený), `DRAW_NO_BET-1/1` (nie je doložené, či sa pri remíze vklad vracia alebo prepadá), `BOTH_SHOOTS_X_GOALS-1/1` (prah v názve boxu), `HALFTIME_VS_FULLTIME`/`HALFTIME_OR_FULLTIME` (scanner takú rodinu nepozná) a `WINNER_WHOLE_MATCH` s výsledkami `10/02` (neúplná dvojitá šanca – chýba `12`). Každý typ má dôvod v `note`.
- Na overenie by bolo treba: pravidlá Tipsportu pre rozsah (riadny čas vs. predĺženie) hokejových/hádzaných totalov a handicapov, vyhodnotenie setu/gamu, pravidlo futbalových totalov (aj polčasových, kým ich `AGENTS.md` zakazuje) a pri `DRAW_NO_BET` správanie pri remíze. Trhy bez sémantiky sa zbierajú a počítajú, len sa neporovnávajú.

### Profily vyhodnotenia stávok (D5 fáza 2, `surebet/settlement_profiles.py`)

Rodiny trhov, pre ktoré existuje profil vyhodnotenia pre Tipsport (význam trhu je doložený,
vyhodnotenie pri odstúpení/skreči, minimalnej dobe apod. **nie**):

| Šport | Rodina | Doložené faktory | Dôkaz |
|---|---|---|---|
| tenis | h2h | retirement: neznáme, player_not_starting: neznáme, min_duration: neznáme | `COVERAGE.md:67` (winner/2/match/na); rev. 2026-11-17 |
| stolný tenis | h2h | retirement: neznáme, player_not_starting: neznáme, min_duration: neznáme | `COVERAGE.md:67`; rev. 2026-11-17 |
| esports | h2h | regulation_vs_overtime: neznáme | `COVERAGE.md:67`; rev. 2026-11-17 |
| hokej | h2h | regulation_vs_overtime: neznáme (3-way = riadny čas, 2-way nemapovaný) | `COVERAGE.md:67` + `docs/tipsport-known-issues.md:137-138`; rev. 2026-11-18 |
| futbal | h2h | postponement: neznáme, regulation_vs_overtime: neznáme (legacy, NEOVERENÉ) | `COVERAGE.md:68`; rev. 2026-11-17 |

Všetkých 5 profilov Tipsportu zostáva na `unverified`; žiadna kombinácia nie je schválená
(`APPROVALS` prázdne). Zoznam otvorených rizík: `docs/settlement-profiles.md`.

## Neznáme, medzery a nepodporované

- **NEOVERENÉ:** správanie živej stránky (limity, 401/403/429, WS handshake), rýchlosť a úplnosť LIVE snímky v čase, či zápas prejde PREMATCH→LIVE s tým istým `matchId`, či PREMATCH `pagination.nextPage` niekedy platí, význam `count`/`treeAvailable` v katalógu, `dateClosed` pri LIVE (začiatok vs. uzávierka).
- **Nepodporované:** per-zápasové detailové kanály, merací režim kapacity, historické kurzy, stávkové karty; futbalové/hokejové totaly a handicapy, hráčske trhy; `refresh`/`boost` pred odoslaním tipu. Natívna predzápasová vetva receivera do arbitráže nevstupuje (kontinuita nepotvrdená); predzápasové ceny do arbitráže dodáva iba `prematch-cdp`.
- **Medzery, ktoré adaptér hlási v `gaps`:** LIVE snímka obsahuje len trhy zobrazené na stránke (nie všetky `countEventTables`), zápasy pred začiatkom sa neexportujú, natívny PREMATCH je nepoužiteľný, TOP nemá identitu typu trhu, stránkovanie ponuky nie je overené. CDP zdroj hlási vlastné medzery: zoznam je len prvý tab a stránka, úplné trhy dáva len detail, LIVE sa v ňom nezbiera (patrí receiveru); pri bulk pohľadoch hlási počet pohľadov, vek najstaršieho a počet zápasov s cenami len zo zoznamu/bulk. Bulk trhy sú bez sémantiky a `complete=True` nedostanú nikdy.
- **CDP: NEOVERENÉ** – správanie živej stránky pri `v2/offer`/`v3/matches/{id}` (limity, 401/403, či detail niekedy vráti menej tabuliek než `countEventTables`), kontinuita predzápasových detailov a to, či Chance posiela tie isté trhy. V zázname `8424987` sedí 9 tabuliek detailu s `countEventTables` 9 v ponuke.
- **Bulk pohľady: len syntetické.** Reálna odpoveď `POST /rest/offer/v3/offer?limit=3000` nie je v repozitári; telo aj tvar odpovede sú z archívneho zberača (`tipsport.js:377-398`, `:876-940`), testy stavajú syntetické telo (`tests_cdp._bulk`). Chýba jedna živá odpoveď na každý pohľad: či `tabs[].matchView` sedí s požiadavkou, či `oppHeaders`/`oppsTab[].id` majú overený tvar a či prázdna odpoveď znamená „nič sa neponúka“.
- **Predzápasový detail bez `countEventTables`:** detail odpoveď počet trhov neuvádza, preto `declared_markets=None` a úplnosť sa opiera o to, že detail je autoritatívny zoznam tabuliek.

## Ako meranie zopakovať

```bash
cd <repo>
./venv/bin/python -m surebet.bookmakers.tipsport.tests      # mapovanie, kontinuita, arbitráž, legacy zhoda
./venv/bin/python -m surebet.bookmakers.tipsport.tests_cdp  # CDP zdroj: zoznam/detail/bulk, čerstvosť, proveniencia, most, dva producenti, zámok
node tools/bet365-cdp/test-tipsport.mjs                     # zberač: poradie, tempo, bulk pohľady, 429, orezanie
./venv/bin/python -m surebet.ingestion evidence tipsport    # tabuľka vyššie
./venv/bin/python -m surebet.ingestion evidence tipsport | diff - /tmp/tipsport-evidence.txt   # kontrola, či sa nič nezmenilo
cd <repo> && ./venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py tipsport --inspector .
```

CDP čísla v „Overené športy…“ sa prepočítajú takto (bez siete, pri čase záznamu):

```bash
./venv/bin/python - <<'PY'
from surebet.bookmakers.tipsport import tests_cdp as t
from surebet.bookmakers.tipsport.cdp_source import CaptureSource
from surebet.bookmakers.tipsport import INFO
from surebet.ingestion.store import OddsStore
from surebet.ingestion import bridge
now = t.CAPTURE_AT
for name, ups in (("detail", [t._detail()]), ("list", [t._list()]), ("both", [t._detail(), t._list()])):
    src = CaptureSource(clock=lambda: now)
    for up in ups:
        src.accept(up)
    store = OddsStore()
    for batch in src.collect():
        store.apply(batch)
    events, rep = bridge.export(store, INFO.bookmaker, False, now)
    print(name, len(events), sum(len(e.markets) for e in events),
          sum(len(q) for e in events for m in e.markets.values() for q in m.values()), dict(rep.fixture_rejections))
PY
```

Tabuľku v tomto dokumente obnov po každej zmene mapovania alebo fixtures; `check_integration.py` porovnáva jej riadky s aktuálnym výstupom a zlyhá, ak sa rozídu.
