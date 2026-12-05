# NikeSK – pokrytie

Posledné meranie: 5. 12. 2026 (Wave 1 `feat/nike-v2-acquisition`, offline) · zdroj čísel: záznamy vo `fixtures/prematch.json.gz` (HAR z 18. 11. 2026) a `fixtures/prematch-extra.json.gz`

## Zhrnutie

Meranie je z **jedného záznamu** (18. 11. 2026, 4 futbalové zápasy), nie z reálneho behu na serveri.
Zozbieraných je 178 trhov a 575 výberov, z toho 92 trhov (20 typov) má overenú sémantiku (v Wave 1 pribudli
futbalové `168`/`169` — oba tímy dajú gól v 1./2. polčase); do arbitráže ide 4 zápasy / 89 trhov / 200 kurzov.
Zápas `1015894699` (92 trhov, promo box `superchance`) sa klasifikuje ako každý iný: promo box je prezentácia,
kým `extras=['SUPER_CHANCE']` je variant (trh `5659` ostáva bez sémantiky). Úplnosť ponuky Niké **nie je
dokázaná** – `Coverage.complete=False` a nikdy nebolo zmerané, koľko trhov stávkovka v danom čase reálne
ponúkala. LIVE sa v tejto ceste nezbiera vôbec.
## Overené športy, súťaže, zápasy a trhy

Čísla nižšie sú presný výstup `python -m surebet.ingestion evidence nike` (bez ručných úprav):

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch | 4 (0) | 1 | 2 | 178 | 54 | 575 (573) | 92 (20) | 4 / 89 / 200 |

### prematch

- Športy (natívny → scanner): `1` → soccer
- Kľúče trhov v arbitráži: `totals` 9, `1h_totals` 5, `2h_totals` 5, `ah` 5, `home_1h_totals` 5, `home_2h_totals` 5, `home_totals` 5, `1h_dc` 4, `1h_dnb` 4, `1h_h2h` 4, `2h_dc` 4, `2h_dnb` 4, `2h_h2h` 4, `away_totals` 4, `btts` 4, `dc` 4, `dnb` 4, `h2h` 4, `away_1h_totals` 2, `away_2h_totals` 2, `1h_btts` 1, `2h_btts` 1
- Vyradené zápasy: –
- Vyradené trhy: `unclassified` 86, `engine_unsupported` 3
- So sémantikou, ale scanner ich neporovnáva: `soccer: winner/2 match overtime scanner neporovnáva` 3
- Trhy bez sémantiky: 34 typov; najčastejšie (typ, počet, príklad – dôvod): `113` 4× (1. gól – natívny typ pre tento šport nemá overený význam), `115` 4× (Chesterfield FC - Cheltenham 1.polčas a zápas – natívny typ pre tento šport nemá overený význam), `116` 4× (1.polčas alebo zápas – natívny typ pre tento šport nemá overený význam), `117` 4× (Chesterfield FC - Cheltenham: Presný výsledok – natívny typ pre tento šport nemá overený význam), `118` 4× (Chesterfield FC - Cheltenham: Presný výsledok – natívny typ pre tento šport nemá overený význam), `120` 4× (Chesterfield FC-Cheltenham: Chesterfield FC dá gól – natívny typ pre tento šport nemá overený význam), `121` 4× (Chesterfield FC - Cheltenham: Cheltenham dá gól – natívny typ pre tento šport nemá overený význam), `127` 4× (Zápas - Súčet gólov párny (+0:0)/nepárny – natívny typ pre tento šport nemá overený význam), `170` 4× (Chesterfield FC - Cheltenham: 1. polčas pár+0:0/nepár – natívny typ pre tento šport nemá overený význam), `171` 4× (Chesterfield FC - Cheltenham: 2. polčas pár+0:0/nepár – natívny typ pre tento šport nemá overený význam), `3099` 4× (Chesterfield FC - Cheltenham: Presný výsledok – natívny typ pre tento šport nemá overený význam), `3128` 4× (CR Flamengo RJ-Atlético PR  : Výsledok a počet gólov v zápase – natívny typ pre tento šport nemá overený význam)
## Dôkazy úplnosti

- **PREMATCH – deklarované počty Niké:** NEOVERENÉ. `betCount` je v odpovediach API a detail sa publikuje
  ako `complete=True` len pri zhode `betCount == len(bets)`, čo dokazuje úplnosť **jednej odpovede**
  detailu, nie úplnosť ponuky (koľko zápasov a trhov Niké celkovo má).
- **PREMATCH – zozbierané:** 4 zápasy / 178 trhov / 575 výberov z jedného záznamu; šport `1` → `soccer`,
  2 súťaže (`/futbal`). Dátum záznamu 18. 11. 2026, trvanie nezmerané (HAR), konfigurácia:
  `collect_all=true`, menu z katalógu stránky (`init-data/portal`, v zázname 32 koreňových menu),
  stránkovanie po `maxBoxOrder` s `limit=100`.
- **Automatická enumerácia od katalógu:** OVERENÉ OFFLINE – zberač číta koreňové menu z
  `init-data/portal` (záznam: 32 menu, `init-data` časť `fixtures/prematch.json.gz`; `menuSlugs`
  v `tools/bet365-cdp/test-nike.mjs`, `test_catalogue_declares_menus` v `tests.py`); pri výpadku
  katalógu platí záložný zoznam. Reálna ponuka Niké sa s ním NEPOROVNALA – deklarované menu sú tie,
  ktoré uvádza sám web.
- **Stránkovanie do konca:** OVERENÉ OFFLINE na tvaroch (`hasMoreBets`, kurzor `maxBoxOrder`, konce
  `done`/`no-cursor`/`repeat`/`cap`, strop 40 strán) – testy `test-nike.mjs`; NEOVERENÉ naživo.
- **Nové/zrušené udalosti:** OVERENÉ OFFLINE na syntetických stranách – zápas, ktorý v úplnom prechode
  menu chýba, sa odošle ako `removed`; neúplný prechod nemaže (`test_incomplete_pass_no_removals`).
  NEOVERENÉ naživo (dvoch rezov v čase z reálnej ponuky niet).
- **Nezávislý zdroj:** NEOVERENÉ – nebolo porovnané s webom Niké ani s inou stávkovkou.
- **LIVE:** NEPOUŽITÉ – CDP cesta LIVE nezbiera.

Úplnosť záznamu nie je úplnosť ponuky; meranie platí len pre uvedený rozsah.

## Dostupné verzus zbierané

- **Zbierané všetko z odpovede:** `cdp_source.py` nefiltruje trhy podľa `KEEP` zoznamu `nike.mjs`;
  s `collect_all: true` ide do brány surové telo API. Preto 88 trhov (`unclassified`) a 3
  (`engine_unsupported`) ostávajú v kontrakte a len sa neporovnávajú.
- **Nezbierané – LIVE:** `INFO.live=False`; LIVE push/REST endpointy sa odmietajú ako `unknown_url`.
- **Menu:** zberač otvára menu z katalógu stránky (v zázname 32 koreňových: futbal, hokej, tenis,
  basketbal, hádzaná, volejbal, stolný tenis, šípky, šach, esport hry…), otáčanie po `ceil(rate)`
  menu za kolo. Menu mimo katalógu ani ligy sa neotvárajú; mapovanie pozná 13 slugov, ostatné sa
  zbierajú so `sport=None` (bez porovnávania).
- **Ručne otvorené pohľady:** žiadne – zberač otvára stránky sám podľa plánu.
- **`Coverage.gaps`:** „úplnosť katalógu nie je overená…“, „LIVE sa nezameriava (INFO.live=False)“
  a dynamicky menu, ktoré v poslednom prechode chýbali, plus reťazce, ktoré nedobehli celé.

## PREMATCH a LIVE

**PREMATCH** – objavuje sa automaticky: zoznam `boxes/search/portal` (menu × dni, stránkovanie) dá
zápasy a ich bety, detail `boxes/extended/sport-event-id` dá ceny. Na zázname je dôkaz cien: 575 výberov
so kurzom, `h2h` pre `1019828022` = 3,55 / 3,55 / 1,89 (`test_accept_list_then_detail_confirmed_at`).
Zmena ceny medzi dvoma capture nie je v zázname – NEOVERENÉ.

**LIVE** – NEPOUŽITÉ. CDP zberač číta len PREMATCH endpointy a balík LIVE položky odmieta; test
`test_real_engine_through_remote_adapter` overuje, že `bridge.export(..., live=True)` je prázdny.
Nezamieňať s tvrdením, že Niké LIVE nemá – má, ale táto vetva ho nezbiera. Protokol `push.nike.sk`
(WS CBOR rámce vs. snímkovanie) a čo na LIVE chýba je v `INTEGRATION.md`.

## Čerstvosť a obnova

- `PRE_MAX_AGE = 120 s` od `captured_at`; po nej cena z arbitráže zmizne a `plan()` ju začne znovu chcieť
  (`test_freshness_stale_and_resync`: platí pri `AT + 119`, prázdne pri `AT + 121`).
- `plan()` vracia `wanted` = zápasy bez detailu alebo s detailom starším než 120 s, zoradené podľa
  začiatku; `test_plan_wanted_sorted_and_fresh_excluded` overuje poradie aj vynechanie čerstvých.
- Starší capture, ktorý príde neskôr (requeue), ceny neprepíše – `_list` aj `_detail` porovnávajú
  `at`/`confirmed_at` a starší zahodia; `test_newest_capture_wins` to overuje pre detail aj zoznam
  a kontroluje, že sa pritom neposunie horizont prunovania dozadu.
- Výpadok: keď automat neposiela, ceny po 120 s expirujú; brána pošle `resync`, balík vráti snapshot
  (`test_freshness_stale_and_resync` overuje `batch.kind == "snapshot"`).
- Interval obnovy detailu naživo (koľkokrát za 120 s sa zápas stihne obnoviť) NEOVERENÝ – závisí od
  `nike_rps` a plánu, v zázname nie je.

## Sémantika trhov

Futbal: klasifikovaných je 18 typov (90 trhov). Dôkaz pre každý typ je v `mapping.RULES` (`Rule.evidence`)
a overujú ho `tests.py` + `tests_prematch.py`; nižšie je zhrnutie. Zdrojom dôkazu je **natívne pole záznamu**
(`markets[].name` v detaile, `betParams`, `tip` a `name` výberov) a Herný plán Niké účinný 1. 7. 2025
(`mapping.PLAN`); nič z toho nie je odvodené z názvu trhu ako „vyzerá to ako u inej stávkovky“.


| Natívny typ | Význam (`Semantics`) | Kľúč scannera | Dôkaz |
|---|---|---|---|
| `361` | 1X2 celý zápas + dvojtip | `h2h`, `dc` | §8.2.1–2, §15.1; tipy 49/88/50 menujú účastníkov a „remíza“, 52/51/53 = 1X/12/X2 |
| `223` | 1X2 1. polčas + dvojtip | `1h_h2h`, `1h_dc` | tamtiež; `markets[].name` = „1. polčas“ |
| `374` | 1X2 2. polčas + dvojtip | `2h_h2h`, `2h_dc` | tamtiež; `markets[].name` = „2.polčas“, ceny nezávislé od `361` (2. polčas 1,43/3,55/10 vs zápas 1,17/6,6/13) |
| `627` | výhra bez remízy (zápas) | `dnb` | §14 bod 10: pri remíze je výherný kurz 1,00 |
| `657` / `658` | výhra bez remízy 1. / 2. polčas | `1h_dnb`, `2h_dnb` | §14 bod 10 + `markets[].name` „Bez remízy 1.pol.“ / „2.pol.“ |
| `122` | oba tímy skórujú | `btts` | §15.1; tipy 49/50 = „áno“/„nie“ |
| `3675` | počet gólov zápasu | `totals_<čiara>` | §15.1; `betParams[0]` = čiara, tipy = „menej ako <čiara>“ / „viac ako <čiara>“ |
| `507` / `508` | počet gólov 1. / 2. polčasu | `1h_totals_...`, `2h_totals_...` | tamtiež + `markets[].name` „Počet gólov 1.polčas“ / „2. polčas“ |
| `623` / `624` | počet gólov domácich / hostí | `home_totals_...`, `away_totals_...` | `markets[].name` „Počet gólov dom.“ / „hos.“ + `header` menuje práve ten tím |
| `4393` / `4396` | počet gólov domácich / hostí v 1. polčase | `home_1h_totals_...`, `away_1h_totals_...` | `markets[].name` „1.polčas počet gólov prvý tím“ / „druhý tím“ |
| `4395` / `4397` | počet gólov domácich / hostí v 2. polčase | `home_2h_totals_...`, `away_2h_totals_...` | `markets[].name` „2.polčas počet gólov prvý tím“ / „druhý tím“ |
| `458` | handicap na góly (čiara domácich) | `ah_<čiara>` | §14.3; tip 49 = „tím −čiara“, tip 50 = „tím +čiara“ (opačné znamienka) |
| `109` | víťaz do rozhodnutia (predĺženie/pokuty) | – (`engine_unsupported`) | §14 bod 6; scanner význam „do rozhodnutia“ neporovnáva (žiadna iná stávkovka ho neponúka ako `h2h`) |

Ostatné športy (dôkaz: Herný plán 000836/2026, účinnosť 1. 12. 2026 + 1. 12. 2026 vzorky
`fixtures/prematch-extra.json.gz`; §15.1 riadny čas predvolený, §14 bod 6 do rozhodnutia,
§14.3 handicap, §14 bod 10 DNB refund):

| Šport | Typy → kľúče |
|---|---|
| Hokej | `363`→`h2h_regtime`/`dc`; `324`→`h2h` iba pri „do rozhodnutia“ (predĺženie **aj** nájazdy); `4135`→`rt_totals_*`; `459`→`rt_ah_*`; `621/622`→`home/away_rt_totals_*`; `383–385`→`p1–p3_h2h`/`dc`; `389–391`→`p1–p3_totals_*`; `10548–10553`→`home/away_p1–p3_totals_*`; `3142`→`p1_ah_*`; `636`→`dnb`; `659–661`→`p1–p3_dnb`; `654`→`rt_btts` |
| Tenis | `367/235/236`→`h2h/set1_h2h/set2_h2h`; `243/580`→`games_totals_*` (match/set1); `3914`→`sets_totals_*`; `241/3141`→`games_ah_*`; `242`→`sets_ah_*`; `1989/1990`→`home/away_games_totals_*` |
| Basketbal | `365`→`h2h_regtime`; `172`→`h2h`; `3126/3127`→`pts_totals/pts_ah_*` (vrátane predĺženia); `3124/3125`→`home/away_pts_totals_*`; `173/175–177`→`1h`/Q1–3 výsledok; `182/419–421`→`1h`/Q1–3 body; `10322`→`1h_pts_ah_*`; `10325`→`q1_pts_ah_*`; `10326/10327`→`home/away_q1_pts_totals_*`. Bez tipu 51 sa dvojtip zbiera bez sémantiky. |
| Hádzaná | `364`→`h2h_regtime`/`dc`; `205`→`rt_totals_*`; `409`→`rt_ah_*`; `209/210`→`home/away_rt_totals_*`; `200/201`→`1h/2h_h2h/DC`; `206`→`1h_totals_*`; `10318`→`1h_ah_*`; `10317/10319`→`1h/2h_dnb` |
| Volejbal | `366/217/218/219`→`h2h/set1–3_h2h`; počty a handicapy zatiaľ bez dokladu účtovania zlatého setu |
| Stolný tenis | `2782`→`h2h` |

Ledger rozhodnutí pre 317 historických dvojíc a samostatný runtime doplnok: [CLASSIFICATION-LEDGER-317.md](CLASSIFICATION-LEDGER-317.md),
[RUNTIME-SPORT-25.md](RUNTIME-SPORT-25.md). Na rovnakom neskoršom vstupe z 25 športov:
11 083 → 21 993 klasifikovaných výstupných trhov. Neznámy settlement profil Niké
neumožňuje overenú arbitráž; pravidlá identity, čerstvosti ani vyrovnania sa nemenia.

## Neznáme, medzery a nepodporované

- Úplnosť katalógu (koľko zápasov/trhov Niké ponúka) – NEOVERENÉ, `complete=False` všade.
- LIVE – neimplementované v tejto ceste.
- Úplnosť jedného menu (či `hasMoreBets` naozaj znamená koniec) – NEOVERENÉ naživo.
- **Rozšírenie klasifikácie Wave 1 (5. 12. 2026, Herný plán Niké 000836/2026):**
  - Doplnených 11 doložených pravidiel: futbal `168`/`169` (1./2. polčas BTTS), hokej `3184`/`4131`/`4132`
    (1./2./3. tretina BTTS), basketbal `10321`/`656`/`10324` (FT/1H/Q1 DNB, bez remízy), hádzaná `5241`
    (FT DNB), volejbal `230`/`3140` (body 1. setu totals/handicap — imunné voči zlatému setu).
  - Rekonštruovaný záznam `prematch-extra.json.gz`: 12 zápasov, 91 kontraktových trhov, **78** (predtým 76)
    má sémantiku aj kľúč enginu (volejbal `4 → 6`). Na produkčnom inventári z 1. 12. 2026
    (`market-inventory-production.json`) pokrývajú bežné (`ordinary`) pravidlá 376 trhov okamžite;
    `656`/`10321`/`10324`/`5241` sú v danej snímke označené `variant=True`, takže ich ochrana `special`
    konzervatívne drží bez sémantiky až kým neprídu v ne-variantnom tvare.
  - Zámerne ponechané bez sémantiky (nejasné vyrovnanie): volejbal celozápasové počty/handicapy
    `228`/`229`/`4289`/`5492` (zlatý set), hokejové OT/SO typy `174`/`178`/`183`/`422`/`10320`/`2510`
    (predĺženie vs. nájazdy), basketbal 2. polčas a 4. štvrtina (nejasné pri predĺžení), e-športy
    (`sport="esports"`, `extra["esport_game"]` zachovaný, bez nepreukázanej sémantiky).
  - Nezaradené a sporné trhy sú agregované do spoločného kontraktu `status()["market_review"]`
    (`mapping.market_review_evidence()`, zoskupené podľa `(sport, type_id, period, reason)`).
- **SRL (Simulated Reality League) — výnimka z Collect all:** audit 1 049 uchovaných produkčných zápasov
  (`classification-input-NikeSK.ndjson`) a oboch záznamov `.json.gz` našiel **0 SRL zápasov**. Napriek tomu
  adaptér implementuje defenzívny filter `is_srl_event()` (príznaky `isVirtual`/`virtual` alebo `\bSRL\b`/
  `simulated reality`/`SR League`) bez zásahu do e-športov (`/counter-strike`, `/dota-2`, `/league-of-legends`,
  `/valorant`, `/efutbal`, `/ehokej`, `/ebasketbal`, `/eamericky-futbal`).
- **Neklasifikované futbalové rodiny (34 typov, 86 trhov v `prematch.json.gz`)** – zbierajú sa, ale nemajú dôkaz vyrovnania:
  - `127`/`170`/`171` pár/nepár, `4113` červené karty – scanner nemá takú rodinu (parita a karty nie sú
    góly ani jedna z jednotiek, ktoré porovnáva);
  - `113`, `120`/`121`, `376`/`379`/`380`/`381`, `123`/`124`, `126`, `4419`–`4424`
    (prvý gól, tím dá gól, gól v každom polčase, vyhrá každý/aspoň jeden polčas,
    viac gólov v jednom polčase) – viacnásobné podmienky bez kľúča scannera a bez pravidla v Hernom pláne;
  - `115`/`116` (polčas a zápas / polčas alebo zápas), `810`, `3128`, `3731` – kombinácie; engine ich
    pozná len ako `x:<časť>&<časť>` s presne danými časťami a ich vyrovnaním, čo pre tieto tvary nie je
    doložené;
  - `117`/`118`/`3099`/`9982`/`9983` presný výsledok, `3727` rozpätie gólov, `3728` presný počet gólov,
    `3732` víťazný rozdiel – intervalové/presné výsledky;
  - `5659` Superšanca – variant (`extras=['SUPER_CHANCE']`), nie bežný trh.
- Čas obnovy detailu naživo a správanie pri 403/429 (zníženie `nike_rps`) – NEOVERENÉ naživo v Wave 1.
- Riziko vyrovnania §13.3 bod 5 (vrátenie TIP-u v kombinácii s istou výhrou) – právne otvorené,
  pozri `INTEGRATION.md`.
## Ako meranie zopakovať

```bash
venv/bin/python -m surebet.ingestion evidence nike
venv/bin/python -m surebet.bookmakers.nike.tests
venv/bin/python -m surebet.bookmakers.nike.tests_prematch
venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py nike --inspector .
```
