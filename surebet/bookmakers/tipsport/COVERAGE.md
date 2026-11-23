# Tipsport SK – pokrytie

Posledné meranie: 16. 11. 2026 · zdroj čísel: záznamy vo `surebet/tipsport_feed/fixtures` (5. 11. 2026), `python -m surebet.ingestion evidence tipsport`

## Zhrnutie

Mapovanie je dokázané na záznamoch: všetkých 113 zápasov LE snímky, 111 po prehratí 65 udalostí, 286 trhov a 622 výberov prejde do kontraktu bez straty a 39 trhov dostane doložený význam (8 typov). Do arbitráže sa z LIVE záznamu dostane 32 zápasov / 34 trhov / 74 kurzov, v druhej nezávislej LIVE relácii 63 / 65 / 138. Predzápasové snímky (detail, TOP, päť ponúk) sa mapujú tiež bez straty, ale zdroj je zámerne nepoužiteľný, takže z nich do arbitráže nevstúpi nič. Proti skutočnej stránke nebolo nič z tohto overené a LIVE snímka LMEG obsahuje len 2–6 z desiatok trhov, ktoré stávkovka pri zápase uvádza – to je nameraná medzera, nie úplnosť.

## Overené športy, súťaže, zápasy a trhy

Tabuľka je výstup `python -m surebet.ingestion evidence tipsport` bez úprav (jeden riadok = jeden súbor záznamu):

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
| live/entities_snapshot + odds_snapshot + updates_tezt.jsonl | 68 (68) | 9 | 35 | 207 | 36 | 451 (409) | 39 (8) | 32 / 34 / 74 |
| live/live_capture_2026-11-05.jsonl | 100 (100) | 9 | 53 | 328 | 39 | 691 (618) | 75 (7) | 63 / 65 / 138 |
| prematch/match_detail_8424987.json | 1 (0) | 1 | 1 | 14 | 9 | 40 (40) | 2 (1) | 1 / 1 / 3 |
| prematch/top_matches_context.json | 29 (0) | 3 | 7 | 56 | 3 | 139 (139) | 0 (0) | 0 / 0 / 0 |
| prematch/offers/competition_6021.json | 8 (0) | 1 | 1 | 16 | 1 | 40 (39) | 8 (1) | 8 / 8 / 24 |
| prematch/offers/competition_9703.json | 5 (0) | 1 | 1 | 10 | 1 | 25 (24) | 5 (1) | 5 / 5 / 15 |
| prematch/offers/esporty_188.json | 54 (0) | 1 | 18 | 52 | 1 | 104 (102) | 50 (1) | 49 / 49 / 98 |
| prematch/offers/florbal_14.json | 8 (0) | 1 | 2 | 16 | 1 | 40 (39) | 0 (0) | 0 / 0 / 0 |
| prematch/offers/supersport_20.json | 21 (0) | 1 | 3 | 42 | 1 | 105 (92) | 21 (1) | 17 / 17 / 51 |

Detail záznamov, ktorý tabuľka nezobrazuje (rovnaký príkaz):

- LIVE `entities+odds+updates`: 9 natívnych športov, z toho `16`→soccer, `188`→esports, `23`→icehockey, `40`→tabletennis, `43`→tennis, `7`→basketball a `18`/`37`/`88` nezmapované (golf, snooker, bedminton). Kľúče v arbitráži: `h2h` 30, `1h_h2h` 2, `h2h_regtime` 2. Vyradené zápasy: `no_engine_markets` 27, `sport_unmapped` 5, `fixture_closed` 4. Vyradené trhy: `unclassified` 155, `market_suspended` 4, `engine_unsupported` 1 (basketbalový polčas – scanner ho neporovnáva). Najčastejšie neklasifikované typy: `WINNER_2W_SET` 28×, `WINNER_GAME` 22×, `ASIAN_TOTAL_WHOLE_MATCH_GAMS` 21×, `ASIAN_TOTAL_SET_GAMS` 17×, `ASIAN_TOTAL_WHOLE_MATCH_GOALS` 15×, `XTH_GOAL` 13×.
- Druhá LIVE relácia `live_capture_2026-11-05.jsonl`: 100 zápasov, 328 trhov, 691 výberov, 75 trhov so sémantikou, do arbitráže 63/65/138. Nezávislá od prvej snímky (iný čas, iné zápasy) – potvrdzuje, že mapovanie nie je našité na jednu snímku.
- Detail `8424987` (hádzaná): 9 tabuliek → 14 trhov / 40 buniek; klasifikované 2 trhy (typ `WINNER_3W`: 1X2 a dvojitá šanca), do arbitráže 1 trh / 3 kurzy (`h2h_regtime`), dvojitá šanca je `engine_unsupported` (hádzaná ju scanner neporovnáva).
- Ponuky: hádzaná `competition_6021` 8 zápasov → 8 trhov v arbitráži, `competition_9703` 5 → 5, `supersport_20` 21 → 17, ešporty `esporty_188` 54 zápasov → 49, florbal `florbal_14` 8 zápasov → 0 (`sport_unmapped`). TOP 29 zápasov → 0 (nemá identitu typu trhu).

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
| Prémiové trhy (totaly, handicapy, sety, gamy, hráčske) | áno, ale bez významu | chýba dôkaz o vyhodnotení; `KNOWN_UNMAPPED` pri každom type |
| 18 nemapovaných športov | áno, `sport_unmapped` | scanner ich nemá (florbal, futsal, box, golf, snooker…) |
| PREMATCH katalóg, ponuky, TOP, detail | áno, snímky | zdroj je nepoužiteľný, do arbitráže nevstupuje |
| Stávkové karty, tikety, prihlásenie | **nie** | mimo verejných dát a mimo pravidiel repozitára |
| Historické kurzy | **nie** | adaptér drží len posledný stav |

## PREMATCH a LIVE

- **LIVE:** zbiera sa z LE/LMEG snímok a verziovaných LE/LMEG udalostí cez receiver; záznam je dôkaz pre mapovanie aj pre kontinuitu (medzera verzie → STALE, test `test_update_stream_replay`). Živý beh nebol meraný.
- **PREMATCH:** zbiera sa z REST snímok (`v6/sports`, `v1/matches/top`, `v2/offer`, `v3/matches/<built-in function id>`); záznamy dokazujú tvary a počty, nie kontinuitu. Zdroj je preto vždy `usable=false` a do arbitráže nevstúpi ani jeden predzápasový kurz.

## Čerstvosť a obnova

- `max_age` LIVE = 30 s (rovnaké ako `LIVE_MAX_AGE_SEC` v `config.py`), PREMATCH = 300 s. LIVE `confirmed_at` = čas posledného rámca, PREMATCH `confirmed_at` = čas svojej snímky (po trhoch).
- Zdroj je nepoužiteľný pri DISCONNECTED (15 s bez kontaktu), STALE (medzera verzií, chybný patch, 45 s ticho) a pri PREMATCH vždy. Testy: `test_unusable_states` (žiadne dáta, medzera, predzápas), `test_update_stream_replay` (duplicita, medzera, obnova novou snímkou), `test_snapshot_delta_removal_resync` (delta, potvrdenie, `removed`, resync).
- Namerané intervaly obnovy: **žiadne**. Záznamy sú dve snímky a 65 udalostí; rýchlosť LIVE aktualizácií sa z nich nedá určiť a adaptér ju ani nemeria.
- Po strate kontinuity sa ďalšia dávka pošle ako snímka (`BatchBuilder.reset` cez `resync`); test to overuje pre LIVE aj PREMATCH.

## Sémantika trhov

- **Klasifikované (4 pravidlá):** `WINNER_3W_2W_2W_3U`/`WINNER_3W`/`WINNER_WHOLE_MATCH` s výsledkami 1/0/2 → winner/3/match/regulation (`h2h` pri futbale, `h2h_regtime` pri hokeji, basketbale a hádzanej); `WINNER_3W_2W_2W_2U` a dvojcestná ponuka → winner/2/match/na (`h2h` pri tenise, stolnom tenise, ešportoch); `WINNER_HALFTIME` → winner/3/half1/regulation (`1h_h2h` pri futbale); sady 10/12/02 → double_chance/3/match/regulation (`dc` pri futbale a hokeji).
- **Dôkaz:** sada výsledkov v dátach (1/0/2 alebo 1/2 alebo 10/12/02), kód trhu a pri polčase label `1.pol`/názov tabuľky. Futbalový 1X2 a dvojitú šancu prevzal legacy provider (`providers/tipsport_sk_live.py:1-10`) – voči pravidlám Tipsportu **NEOVERENÉ**.
- **Neklasifikované (14 typov v LIVE zázname, 8 v detaile):** najčastejšie `WINNER_2W_SET` (28×), `WINNER_GAME` (22×), `ASIAN_TOTAL_WHOLE_MATCH_GAMS` (21×), `ASIAN_TOTAL_SET_GAMS` (17×), `ASIAN_TOTAL_WHOLE_MATCH_GOALS` (15×), `XTH_GOAL` (13×); v detaile `ASIAN_TOTAL-1/1` (3×), `TOTAL_PARTICIPANT-1/1` (2×), `WINNER_3W-1/2` (2× – polčas detailu nesie poradové čísla ponuky, nie kódy výsledkov). Každý typ má dôvod v `mapping.KNOWN_UNMAPPED` a v `note` trhu.
- Na overenie by bolo treba: pravidlá Tipsportu pre riadny čas/obdobie (futbalové totaly a handicapy), vyhodnotenie setu/gamu, a druhý zdroj s rovnakým kľúčom. Trhy bez sémantiky sa zbierajú a počítajú, len sa neporovnávajú.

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
- **Nepodporované:** per-zápasové detailové kanály, merací režim kapacity,historické kurzy, stávkové karty; PREMATCH v arbitráži; totaly/handicapy/sety/hráčske trhy; `refresh`/`boost` pred odoslaním tipu.
- **Medzery, ktoré adaptér hlási v `gaps`:** LIVE snímka obsahuje len trhy zobrazené na stránke (nie všetky `countEventTables`), zápasy pred začiatkom sa neexportujú, PREMATCH je nepoužiteľný, TOP nemá identitu typu trhu, stránkovanie ponuky nie je overené.
- **Predzápasový detail bez `countEventTables`:** detail odpoveď počet trhov neuvádza, preto `declared_markets=None` a úplnosť sa opiera o to, že detail je autoritatívny zoznam tabuliek.

## Ako meranie zopakovať

```bash
cd <repo>
./venv/bin/python -m surebet.bookmakers.tipsport.tests      # mapovanie, kontinuita, arbitráž, legacy zhoda
./venv/bin/python -m surebet.ingestion evidence tipsport    # tabuľka vyššie
./venv/bin/python -m surebet.ingestion evidence tipsport | diff - /tmp/tipsport-evidence.txt   # kontrola, či sa nič nezmenilo
cd <repo> && ./venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py tipsport
```

Tabuľku v tomto dokumente obnov po každej zmene mapovania alebo fixtures; `check_integration.py` porovnáva jej riadky s aktuálnym výstupom a zlyhá, ak sa rozídu.
